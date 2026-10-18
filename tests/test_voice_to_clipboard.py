"""Приём аудио на POST /vtc и smoke точки входа.

Распознавание, LLM, журнал, Telegram и буфер обмена подменены: проверяется только
то, что сервис достаёт из запроса и что отвечает клиенту.
"""

import asyncio

import httpx
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

import voice_to_clipboard as vtc


@pytest.fixture
def received():
    return {}


@pytest.fixture
def client(monkeypatch, tmp_path, received):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("редактор", encoding="utf-8")
    monkeypatch.setattr(vtc, "PROMPT_PATH", prompt)
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "")

    async def transcribe(audio, mime, _client):
        received.update(audio=audio, mime=mime)
        return "сырой текст"

    async def edit_text(_raw, _prompt, _client):
        return "готовый текст"

    async def deliver(_text, _client):
        pass

    monkeypatch.setattr(vtc, "transcribe", transcribe)
    monkeypatch.setattr(vtc, "edit_text", edit_text)
    monkeypatch.setattr(vtc, "append_note", lambda _text: None)
    monkeypatch.setattr(vtc, "send_telegram", deliver)
    monkeypatch.setattr(vtc, "send_clipboard", deliver)
    with TestClient(vtc.app) as c:
        yield c


def test_health(client):
    r = client.get("/vtc/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "prompt_chars": len("редактор")}


def test_raw_body(client, received):
    r = client.post("/vtc", content=b"AUDIO", headers={"Content-Type": "audio/ogg"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "text": "готовый текст"}
    assert received == {"audio": b"AUDIO", "mime": "audio/ogg"}


# Находка 2026-09-19: файл из multipart отвергался с 400 — проверка шла против
# fastapi.UploadFile, а форма отдаёт базовый starlette.datastructures.UploadFile.
@pytest.mark.parametrize("field", ["file", "data"])
def test_multipart_file(client, received, field):
    r = client.post("/vtc", files={field: ("voice.m4a", b"AUDIO", "audio/mp4")})
    assert r.status_code == 200
    assert received == {"audio": b"AUDIO", "mime": "audio/mp4"}


@pytest.mark.parametrize("kwargs", [
    {"content": b"", "headers": {"Content-Type": "audio/mp4"}},
    {"files": {"other": ("voice.m4a", b"AUDIO", "audio/mp4")}},
    {"files": {"file": (None, "не файл")}},
], ids=["empty", "multipart-no-field", "multipart-field-not-file"])
def test_rejects_bad_request(client, received, kwargs):
    r = client.post("/vtc", **kwargs)
    assert r.status_code == 400
    assert received == {}


@pytest.mark.parametrize("auth, status", [
    ("Bearer secret", 200), ("Bearer wrong", 401), (None, 401), ("Bearer sécret".encode(), 401),
], ids=["ok", "wrong", "missing", "non-ascii"])
def test_webhook_token(client, monkeypatch, auth, status):
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "secret")
    headers = {"Content-Type": "audio/mp4"} | ({"Authorization": auth} if auth else {})
    r = client.post("/vtc", content=b"AUDIO", headers=headers)
    assert r.status_code == status


# Находка 2026-10-17: сетевая ошибка доставки (work выключен, Telegram недоступен)
# не попадала в журнал сервиса — оставалось только «Task exception was never retrieved».
def test_delivery_failure_is_logged(caplog):
    async def send_clipboard():
        raise httpx.ConnectError("All connection attempts failed")

    async def main():
        vtc._fire(send_clipboard())
        await asyncio.gather(*vtc._background_tasks, return_exceptions=True)

    asyncio.run(main())
    assert "send_clipboard: ConnectError('All connection attempts failed')" in caplog.text


def test_rejects_over_limit(client, received, monkeypatch):
    monkeypatch.setattr(vtc, "MAX_AUDIO_BYTES", 4)
    r = client.post("/vtc", content=b"AUDIO", headers={"Content-Type": "audio/mp4"})
    assert r.status_code == 413
    assert received == {}


# Находка 2026-10-10: без Content-Length (chunked) предел проверялся только после того,
# как всё тело уже прочитано в память.
@pytest.mark.parametrize("ctype", ["audio/mp4", "multipart/form-data; boundary=x"])
def test_chunked_over_limit_stops_reading(monkeypatch, ctype):
    monkeypatch.setattr(vtc, "MAX_AUDIO_BYTES", 10)
    pulled = 0

    async def receive():
        nonlocal pulled
        pulled += 1
        return {"type": "http.request", "body": b"x" * 4, "more_body": pulled < 100}

    scope = {"type": "http", "method": "POST", "path": "/vtc",
             "headers": [(b"content-type", ctype.encode())]}
    with pytest.raises(HTTPException) as e:
        asyncio.run(vtc.read_audio(Request(scope, receive)))
    assert e.value.status_code == 413
    assert pulled == 3
