"""Сервис /vtc: приём аудио, стадии распознавания и редактуры, доставки, карточки.

Две подмены. `client` заменяет стадии и доставки целиком — проверяется приём запроса.
`live` оставляет настоящие функции, а сеть (шлюз, Telegram, слушатель буфера) отдаёт
httpx.MockTransport; журнал пишется во временный каталог.
"""

import asyncio
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import httpx
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

import voice_to_clipboard as vtc


@pytest.fixture(autouse=True)
def config(monkeypatch, tmp_path):
    monkeypatch.setattr(vtc, "STATE_PATH", tmp_path / "state.sqlite3", raising=False)
    open_state = vtc._open_state

    def open_test_state():
        open_state()
        # Эти тесты моделируют ошибки записи и перезапуск процесса. ОС и диск остаются
        # доступными, поэтому принудительная синхронизация кэша с диском не нужна.
        vtc._db.execute("PRAGMA synchronous = OFF")

    monkeypatch.setattr(vtc, "_open_state", open_test_state)
    for mode in vtc.MODES:
        name = "prompt.md" if mode == "proof" else f"prompt-{mode}.md"
        (tmp_path / name).write_text(f"промпт {mode}", encoding="utf-8")
    monkeypatch.setattr(vtc, "PROMPT_PATH", tmp_path / "prompt.md")
    monkeypatch.setattr(vtc, "DICTIONARY_PATH", tmp_path / "dictionary.md")
    monkeypatch.setattr(vtc, "NOTES_FILE", tmp_path / "notes" / "journal.md")
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "")
    monkeypatch.setattr(vtc, "WEBHOOK_AUTH", "off")
    monkeypatch.setattr(vtc, "CLIPBOARD_TOKEN", "")
    monkeypatch.setattr(vtc, "CLIPBOARD_AUTH", "off")
    monkeypatch.setattr(vtc, "TG_BOT_TOKEN", "tg")
    monkeypatch.setattr(vtc, "TG_CHAT_ID", "test-chat")
    monkeypatch.setattr(vtc, "RETRY_PAUSES", (0, 0))
    monkeypatch.setattr(vtc, "SHUTDOWN_GRACE", 5)
    vtc._history.clear()
    vtc._reset_stats()


@pytest.fixture
def received():
    return {}


@pytest.fixture
def client(monkeypatch, received):
    async def transcribe(audio, mime, _client):
        received.update(audio=audio, mime=mime)
        return "сырой текст"

    async def edit_text(_raw, _prompt, _client, _mode):
        return "готовый текст"

    async def deliver(*_args):
        pass

    monkeypatch.setattr(vtc, "transcribe", transcribe)
    monkeypatch.setattr(vtc, "edit_text", edit_text)
    monkeypatch.setattr(vtc, "append_note", lambda *_args: None)
    monkeypatch.setattr(vtc, "send_telegram", deliver)
    monkeypatch.setattr(vtc, "send_clipboard", deliver)
    with TestClient(vtc.app) as c:
        yield c


def llm_reply(content, finish="stop"):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}]}


class Upstream:
    """Ответы шлюза, Telegram и слушателя буфера; обработчик может быть и корутиной."""

    def __init__(self):
        self.asr = lambda req: httpx.Response(200, json={"text": "сырой текст"})
        self.llm = lambda req: httpx.Response(200, json=llm_reply("готовый текст"))
        self.tg = lambda req: httpx.Response(200, json={"ok": True})
        self.clip = lambda req: httpx.Response(200, json={"ok": True, "applied": True})
        self.calls = []

    def handler(self, request):
        url = str(request.url)
        kind = ("asr" if url == vtc.WHISPER_URL else "llm" if url == vtc.LLM_URL
                else "clip" if url == vtc.CLIPBOARD_URL else "tg")
        self.calls.append((kind, request))
        return getattr(self, kind)(request)

    def count(self, kind):
        return sum(k == kind for k, _ in self.calls)

    def sent(self, kind):
        return [json.loads(r.content) for k, r in self.calls if k == kind]


@pytest.fixture
def upstream():
    return Upstream()


@pytest.fixture
def live(monkeypatch, upstream):
    real = httpx.AsyncClient
    # Клиент создаёт lifespan: так проверяется и то, что он закрывается после доставок.
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(upstream.handler)))
    with TestClient(vtc.app) as c:
        yield c


def post_audio(c, audio=b"AUDIO", path="/vtc", headers=None):
    return c.post(path, content=audio, headers={"Content-Type": "audio/mp4", **(headers or {})})


def settle(c):
    """Дождаться фоновых доставок."""
    c.portal.call(vtc._drain)


# --- приём запроса -----------------------------------------------------------------------

def test_health(client):
    r = client.get("/vtc/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_raw_body(client, received):
    r = client.post("/vtc", content=b"AUDIO", headers={"Content-Type": "audio/ogg"})
    assert r.status_code == 200
    assert r.json() | {"id": None} == {"ok": True, "id": None, "text": "готовый текст", "mode": "proof",
                                       "to": list(vtc.TARGETS)}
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


@pytest.mark.parametrize("query", ["mode=poem", "to=fax", "to=clipboard,fax"])
def test_rejects_unknown_options(client, received, query):
    r = client.post(f"/vtc?{query}", content=b"AUDIO", headers={"Content-Type": "audio/mp4"})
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


@pytest.mark.parametrize("path", ["/vtc/stats", "/vtc/abc", "/vtc/abc/redo"])
def test_service_endpoints_need_token(client, monkeypatch, path):
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "secret")
    r = client.request("POST" if path.endswith("redo") else "GET", path)
    assert r.status_code == 401


# Находка 2026-10-21: пустой WEBHOOK_TOKEN молча открывал опубликованный /vtc.
@pytest.mark.parametrize("auth_flag", ["WEBHOOK_AUTH", "CLIPBOARD_AUTH"])
def test_startup_refuses_empty_token(monkeypatch, auth_flag):
    monkeypatch.setattr(vtc, auth_flag, "on")
    with pytest.raises(RuntimeError, match=auth_flag):
        with TestClient(vtc.app):
            pass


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


# --- стадии и доставки --------------------------------------------------------------------

def test_full_chain(live, upstream):
    r = post_audio(live)
    assert r.status_code == 200 and r.json()["text"] == "готовый текст"
    settle(live)
    d = vtc._history[r.json()["id"]]
    assert d.delivery == {"clipboard": "ok", "telegram": "ok", "journal": "ok"}
    assert upstream.sent("tg") == [{"chat_id": vtc.TG_CHAT_ID, "text": "готовый текст"}]
    assert upstream.sent("clip") == [{"message": "готовый текст", "seq": d.seq, "id": d.id}]
    assert vtc.NOTES_FILE.read_text(encoding="utf-8") == f"{d.received:%Y.%m.%d %H:%M:%S}\nготовый текст\n\n"


# Находка 2026-10-21: пустой ответ распознавания шёл в редактор, а пустой итог — в буфер.
def test_silence_skips_editor_and_delivery(live, upstream):
    upstream.asr = lambda req: httpx.Response(200, json={"text": "   "})
    r = post_audio(live)
    assert r.status_code == 422 and r.json()["stage"] == "asr"
    settle(live)
    assert [k for k, _ in upstream.calls] == ["asr"]
    assert not vtc.NOTES_FILE.exists()


@pytest.mark.parametrize("reply", [
    httpx.Response(200, json=llm_reply("обрезанный те", finish="length")),
    httpx.Response(200, json=llm_reply("", finish="content_filter")),
    httpx.Response(200, json=llm_reply(None)),
    httpx.Response(200, json=llm_reply("   ")),
    httpx.Response(200, json={"choices": []}),
    httpx.Response(200, text="<html>"),
    httpx.Response(500, json={"error": "upstream"}),
], ids=["length", "content-filter", "null", "blank", "no-choices", "not-json", "http-500"])
def test_editor_failure_keeps_raw(live, upstream, reply):
    upstream.llm = lambda req: reply
    r = post_audio(live)
    assert r.status_code == 502
    assert r.json() | {"id": None, "error": None} == {"ok": False, "id": None, "stage": "llm",
                                                      "error": None, "raw": "сырой текст"}
    settle(live)
    # Сырой текст — в историю с пометкой, но не в буфер: он не выдаётся за отредактированный.
    [tg] = upstream.sent("tg")
    assert "без правки" in tg["text"] and tg["text"].endswith("сырой текст")
    assert "без правки" in vtc.NOTES_FILE.read_text(encoding="utf-8")
    assert upstream.count("clip") == 0


def test_asr_timeout_is_504(live, upstream):
    def slow(req):
        raise httpx.ReadTimeout("slow", request=req)

    upstream.asr = slow
    r = post_audio(live)
    assert r.status_code == 504
    assert r.json()["stage"] == "asr" and "raw" not in r.json()
    assert upstream.count("llm") == 0


# Находка 2026-10-21: сбой записи журнала до рассылки оставлял без Telegram и буфера.
def test_journal_failure_does_not_block_other_targets(live, upstream, monkeypatch):
    def broken(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(vtc, "append_note", broken)
    r = post_audio(live)
    assert r.status_code == 200
    settle(live)
    d = vtc._history[r.json()["id"]]
    assert d.delivery["journal"].startswith("failed: OSError")
    assert d.delivery["telegram"] == d.delivery["clipboard"] == "ok"


def test_journal_preserves_owner_and_closes_fences(monkeypatch):
    def forbidden(*_args):
        pytest.fail("the service must not change the journal owner")

    monkeypatch.setattr(vtc.os, "chown", forbidden, raising=False)
    vtc.append_note("~~~py\npass", vtc.datetime(2026, 10, 26, 9, 0))
    assert vtc.NOTES_FILE.read_text(encoding="utf-8") == "2026.10.26 09:00:00\n~~~py\npass\n~~~\n\n"


# Находка 2026-10-26: нечитаемый промпт вылетал из handle мимо StageError — клиент получал
# 500 фреймворка без тела карточки.
def test_missing_prompt_is_stage_error(live, upstream):
    vtc.PROMPT_PATH.unlink()
    r = post_audio(live)
    assert r.status_code == 500
    assert r.json() | {"id": None} == {"ok": False, "id": None, "stage": "prompt",
                                       "error": "промпт не прочитан", "raw": "сырой текст"}
    assert upstream.count("llm") == 0


# Находка 2026-10-21: lifespan закрывал общий клиент, не дождавшись доставок.
def test_shutdown_waits_for_deliveries(monkeypatch, upstream):
    async def slow_clip(req):
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={"ok": True, "applied": True})

    upstream.clip = slow_clip
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(upstream.handler)))
    with TestClient(vtc.app) as c:
        did = post_audio(c).json()["id"]
    assert vtc._history[did].delivery["clipboard"] == "ok"


def test_shutdown_cancels_after_grace(monkeypatch, upstream):
    async def hung_clip(req):
        await asyncio.sleep(30)

    upstream.clip = hung_clip
    monkeypatch.setattr(vtc, "SHUTDOWN_GRACE", 0.1)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(upstream.handler)))
    started = time.monotonic()
    with TestClient(vtc.app) as c:
        did = post_audio(c).json()["id"]
    assert vtc._history[did].delivery["clipboard"] == "cancelled"
    assert time.monotonic() - started < 5


# Находка 2026-10-21: медленная ранняя диктовка ложилась в буфер поверх свежей. Порядок
# задаёт seq приёма; отбрасывает позднюю старую — слушатель (тесты Pester).
def test_seq_follows_receipt_not_completion(live, upstream):
    release = threading.Event()

    async def asr(req):
        old = b"OLD" in req.content
        if old:
            await asyncio.to_thread(release.wait, 5)
        return httpx.Response(200, json={"text": "old" if old else "new"})

    upstream.asr = asr
    upstream.llm = lambda req: httpx.Response(200, json=llm_reply(json.loads(req.content)["messages"][1]["content"]))
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(post_audio, live, b"OLD")
        while not vtc._history:
            time.sleep(0.01)
        assert post_audio(live, b"NEW").status_code == 200
        release.set()
        assert first.result().status_code == 200
    settle(live)
    new, old = upstream.sent("clip")
    assert (new["message"], old["message"]) == ("new", "old")
    assert old["seq"] < new["seq"]


@pytest.mark.parametrize("reply, status", [
    (httpx.Response(200, json={"ok": True, "applied": False, "reason": "stale"}), "stale"),
    (httpx.Response(200, json={"ok": True, "applied": False, "reason": "history"}), "stored"),
    (httpx.Response(200, text="OK"), "ok"),  # слушатель до 2026-10-21
    (httpx.Response(503, json={"ok": False, "error": "clipboard busy"}), "failed"),
    (httpx.Response(401, text="unauthorized"), "failed"),
    (httpx.Response(204), "failed"),
    (httpx.Response(200, text="<html>OK</html>"), "failed"),
    (httpx.Response(200, json={"ok": False, "applied": False, "reason": "stale"}), "failed"),
    (httpx.Response(200, json={"ok": True, "applied": 1}), "failed"),
    (httpx.Response(200, json={"ok": True, "applied": False}), "failed"),
], ids=["stale", "stored", "old-listener", "busy", "unauthorized", "no-content", "html",
        "not-ok", "non-boolean", "no-reason"])
def test_clipboard_reply_status(live, upstream, reply, status):
    upstream.clip = lambda req: reply
    did = post_audio(live).json()["id"]
    settle(live)
    assert vtc._history[did].delivery["clipboard"].split(":")[0] == status
    queued = live.get("/vtc/clipboard/pending").json()["items"]
    assert [item["id"] for item in queued] == ([did] if status == "failed" else [])
    # 5xx повторяется до трёх попыток, 401 — нет.
    assert upstream.count("clip") == (3 if reply.status_code == 503 else 1)


def test_clipboard_bearer(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "CLIPBOARD_TOKEN", "clip-secret")
    post_audio(live)
    settle(live)
    [(_, req)] = [c for c in upstream.calls if c[0] == "clip"]
    assert req.headers["authorization"] == "Bearer clip-secret"


# Находка 2026-10-21: текст длиннее 4096 символов Telegram не принимает.
def test_telegram_splits_long_text(live, upstream):
    text = ("абзац " * 400 + "\n\n") * 3
    upstream.asr = lambda req: httpx.Response(200, json={"text": text})
    upstream.llm = lambda req: httpx.Response(200, json=llm_reply(text))
    post_audio(live)
    settle(live)
    sent = [m["text"] for m in upstream.sent("tg")]
    assert len(sent) > 1
    assert all(vtc._units(s) <= vtc.TG_LIMIT for s in sent)
    assert [s.split(" ", 1)[0] for s in sent] == [f"({i}/{len(sent)})" for i in range(1, len(sent) + 1)]
    assert " ".join(s.split(" ", 1)[1] for s in sent).split() == text.split()


def test_split_counts_utf16_units():
    # Эмодзи за пределами BMP — две единицы: в 10 единиц влезает пять.
    assert vtc.split_message("😀" * 6 + " конец", 10) == ["😀" * 5, "😀 конец"]
    assert vtc.split_message("один два три", 8) == ["один два", " три"]
    assert vtc.split_message("коротко", 10) == ["коротко"]
    assert vtc.split_message("😀😀", 1) == ["😀", "😀"]
    assert vtc.split_message("ab\ud83d\ude00c", 3) == ["ab", "\ud83d\ude00c"]


def test_telegram_chunks_keep_blank_lines_and_use_full_single_message_limit():
    single = "x" * (vtc.TG_LIMIT - 1)
    assert vtc._telegram_parts(single, legacy=False) == [single]
    for text in ("foo\n\n" + "a " * 5000, "x" * (vtc.TG_LIMIT - 10) + "\n" * 20):
        parts = vtc._telegram_parts(text, legacy=False)
        assert "".join(parts) == text
        assert all(part.strip() and vtc._units(f"({i}/{len(parts)}) {part}") <= vtc.TG_LIMIT
                   for i, part in enumerate(parts, 1))


def test_telegram_retries_429_not_401(live, upstream):
    replies = iter([httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 0}}),
                    httpx.Response(200, json={"ok": True})])
    upstream.tg = lambda req: next(replies)
    did = post_audio(live).json()["id"]
    settle(live)
    assert vtc._history[did].delivery["telegram"] == "ok" and upstream.count("tg") == 2

    upstream.tg = lambda req: httpx.Response(401, json={"ok": False})
    did = post_audio(live, b"OTHER").json()["id"]
    settle(live)
    assert vtc._history[did].delivery["telegram"].startswith("failed") and upstream.count("tg") == 3


def test_retry_after_too_long_is_not_waited(live, upstream):
    upstream.tg = lambda req: httpx.Response(429, headers={"Retry-After": "3600"})
    did = post_audio(live).json()["id"]
    settle(live)
    assert upstream.count("tg") == 1
    assert "HTTP 429" in vtc._history[did].delivery["telegram"]


# --- режимы, назначения, словарь -----------------------------------------------------------

def test_mode_selects_prompt(live, upstream):
    assert post_audio(live, path="/vtc?mode=verbatim").json()["mode"] == "verbatim"
    [req] = upstream.sent("llm")
    assert req["messages"][0] == {"role": "system", "content": "промпт verbatim"}


def test_dictionary_goes_into_prompt(live, upstream):
    vtc.DICTIONARY_PATH.write_text("# как вести словарь\nКовальчук — фамилия\n\nQwen — модель", encoding="utf-8")
    post_audio(live)
    system = upstream.sent("llm")[0]["messages"][0]["content"]
    assert system == f"промпт proof\n\n{vtc.DICTIONARY_INTRO}\n<dictionary>\nКовальчук — фамилия\nQwen — модель\n</dictionary>"


def test_dictionary_of_comments_only_is_no_dictionary(live, upstream):
    vtc.DICTIONARY_PATH.write_text("# пока пусто\n", encoding="utf-8")
    post_audio(live)
    assert upstream.sent("llm")[0]["messages"][0]["content"] == "промпт proof"


@pytest.mark.parametrize("to, expected", [
    ("clipboard", {"clipboard": "ok", "telegram": "skipped", "journal": "skipped"}),
    ("telegram,journal", {"clipboard": "skipped", "telegram": "ok", "journal": "ok"}),
    ("", {"clipboard": "skipped", "telegram": "skipped", "journal": "skipped"}),
])
def test_targets(live, upstream, to, expected):
    r = post_audio(live, path=f"/vtc?to={to}")
    assert r.json()["text"] == "готовый текст"
    settle(live)
    assert vtc._history[r.json()["id"]].delivery == expected
    assert upstream.count("clip") == (expected["clipboard"] == "ok")


# --- повторная отправка, карточка, повтор без аудио, статистика ----------------------------

def test_idempotency_key_returns_first_result(live, upstream):
    first = post_audio(live, headers={"Idempotency-Key": "k1"})
    again = post_audio(live, headers={"Idempotency-Key": "k1"})
    assert again.status_code == 200 and again.json() == first.json()
    assert upstream.count("asr") == upstream.count("llm") == 1
    settle(live)
    assert upstream.count("tg") == upstream.count("clip") == 1


def test_idempotency_key_with_other_audio_is_conflict(live, upstream):
    post_audio(live, headers={"Idempotency-Key": "k1"})
    assert post_audio(live, b"OTHER", headers={"Idempotency-Key": "k1"}).status_code == 409


def test_same_audio_without_key_is_a_retry(live, upstream):
    assert post_audio(live).json() == post_audio(live).json()
    assert upstream.count("asr") == 1
    # Другой режим — уже не повтор, а новая обработка того же аудио.
    post_audio(live, path="/vtc?mode=message")
    assert upstream.count("asr") == 2


@pytest.mark.parametrize("key_first", [False, True])
def test_retry_with_key_added_or_removed(live, upstream, key_first):
    keyed = {"Idempotency-Key": "k1"}
    first = post_audio(live, headers=keyed if key_first else None)
    again = post_audio(live, headers=None if key_first else keyed)
    assert again.status_code == 200 and again.json() == first.json()
    # Ключ, добавленный при повторе, теперь тоже связан с исходной записью.
    assert post_audio(live, b"OTHER", headers=keyed).status_code == 409
    settle(live)
    assert upstream.count("asr") == upstream.count("llm") == 1
    assert upstream.count("tg") == upstream.count("clip") == 1


def test_distinct_keys_allow_same_audio_and_key_conflict_has_priority(live, upstream):
    first = post_audio(live, headers={"Idempotency-Key": "k1"})
    second = post_audio(live, headers={"Idempotency-Key": "k2"})
    assert first.json()["id"] != second.json()["id"]
    post_audio(live, b"OTHER")
    # Совпадение по аудио с более новой бесключевой записью не скрывает конфликт ключа.
    assert post_audio(live, b"OTHER", headers={"Idempotency-Key": "k1"}).status_code == 409
    assert upstream.count("asr") == 3


def test_failed_attempt_is_processed_again(live, upstream):
    upstream.asr = lambda req: httpx.Response(500)
    assert post_audio(live).status_code == 502
    upstream.asr = lambda req: httpx.Response(200, json={"text": "сырой текст"})
    assert post_audio(live).status_code == 200


def test_retry_during_processing_waits_for_result(live, upstream):
    release = threading.Event()

    async def asr(req):
        await asyncio.to_thread(release.wait, 5)
        return httpx.Response(200, json={"text": "сырой текст"})

    upstream.asr = asr
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(post_audio, live)
        while not vtc._history:
            time.sleep(0.01)
        second = pool.submit(post_audio, live)
        time.sleep(0.05)
        release.set()
        assert second.result().json() == first.result().json()
    assert upstream.count("asr") == 1


def test_card(live, upstream):
    did = post_audio(live).json()["id"]
    settle(live)
    card = live.get(f"/vtc/{did}").json()
    assert (card["raw"], card["text"], card["mode"]) == ("сырой текст", "готовый текст", "proof")
    assert card["delivery"] == {"clipboard": "ok", "telegram": "ok", "journal": "ok"}
    assert set(card["timings"]) == {"receive", "asr", "llm"}
    assert live.get("/vtc/nope").status_code == 404


def test_card_expires(live, monkeypatch):
    did = post_audio(live).json()["id"]
    settle(live)
    expiry = vtc._history[did].seq / 1e6 + vtc.HISTORY_TTL + 1
    monkeypatch.setattr(vtc.time, "time", lambda: expiry)
    assert live.get(f"/vtc/{did}").status_code == 404


def test_redo_delivers_without_new_audio(live, upstream):
    did = post_audio(live).json()["id"]
    r = live.post(f"/vtc/{did}/redo?to=clipboard")
    assert r.status_code == 200 and r.json()["id"] != did and r.json()["text"] == "готовый текст"
    settle(live)
    assert upstream.count("asr") == upstream.count("llm") == 1
    assert [m["message"] for m in upstream.sent("clip")] == ["готовый текст"] * 2
    assert upstream.count("tg") == 1


@pytest.mark.parametrize("edit", [False, True])
def test_redo_reuses_active_delivery_but_allows_later_repeat(live, upstream, edit):
    did = post_audio(live, path="/vtc?to=").json()["id"]
    settle(live)
    release = live.portal.call(asyncio.Event)
    started = threading.Event()

    async def clipboard(req):
        started.set()
        await release.wait()
        return httpx.Response(200, json={"ok": True, "applied": True})

    upstream.clip = clipboard
    path = f"/vtc/{did}/redo?to=clipboard&edit={int(edit)}"
    try:
        first = live.post(path)
        assert started.wait(0.5)
        again = live.post(path)
        assert first.status_code == again.status_code == 200
        assert again.json() == first.json()
        assert upstream.count("clip") == 1
    finally:
        live.portal.call(release.set)
    settle(live)
    later = live.post(path)
    assert later.json()["id"] != first.json()["id"]
    settle(live)
    assert upstream.count("asr") == 1
    for response in (first, later):
        assert vtc._history[response.json()["id"]].delivery["clipboard"] == "ok"
    assert upstream.count("llm") == 1 + 2 * edit
    assert upstream.count("clip") == 2


def test_redo_during_editing_waits_for_same_result(live, upstream):
    did = post_audio(live, path="/vtc?to=").json()["id"]
    settle(live)

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def editor(req):
            started.set()
            await release.wait()
            return httpx.Response(200, json=llm_reply("новый текст"))

        upstream.llm = editor
        request = Request({"type": "http", "app": vtc.app})
        first = asyncio.create_task(vtc.redo(did, request, edit=True))
        second = None
        try:
            await started.wait()
            second = asyncio.create_task(vtc.redo(did, request, edit=True))
            await asyncio.sleep(0)  # второй вызов доходит до ожидания результата первого
            assert not first.done() and not second.done()
            assert len(vtc._history) == 2
        finally:
            release.set()
            responses = await asyncio.gather(first, *([second] if second is not None else []))
        assert responses[0].body == responses[1].body

    live.portal.call(run)
    assert upstream.count("asr") == 1 and upstream.count("llm") == 2


@pytest.mark.parametrize("options", ["edit=1&to=clipboard", "mode=message&to=clipboard",
                                     "to=clipboard,telegram"])
def test_redo_with_different_options_is_a_new_operation(live, upstream, options):
    did = post_audio(live, path="/vtc?to=").json()["id"]
    settle(live)
    release = live.portal.call(asyncio.Event)

    async def clipboard(req):
        await release.wait()
        return httpx.Response(200, json={"ok": True, "applied": True})

    upstream.clip = clipboard
    try:
        first = live.post(f"/vtc/{did}/redo?to=clipboard")
        other = live.post(f"/vtc/{did}/redo?{options}")
        assert other.status_code == 200 and other.json()["id"] != first.json()["id"]
    finally:
        live.portal.call(release.set)
    settle(live)
    assert upstream.count("clip") == 2
    for response in (first, other):
        assert vtc._history[response.json()["id"]].delivery["clipboard"] == "ok"


def test_redo_after_editor_failure_edits_again(live, upstream):
    upstream.llm = lambda req: httpx.Response(504)
    did = post_audio(live).json()["id"]
    upstream.llm = lambda req: httpx.Response(200, json=llm_reply("исправлено"))
    r = live.post(f"/vtc/{did}/redo?mode=message")
    assert r.json()["text"] == "исправлено" and upstream.count("asr") == 1
    assert upstream.sent("llm")[-1]["messages"][0]["content"] == "промпт message"


# Находка 2026-10-26: без `to` режим повтора не проверялся и доходил до чтения prompt-<mode>.md.
def test_redo_rejects_unknown_mode(live, upstream):
    did = post_audio(live).json()["id"]
    r = live.post(f"/vtc/{did}/redo?mode=poem")
    assert r.status_code == 400
    assert upstream.count("llm") == 1


# Идея 2026-10-21: диктовки, не дошедшие до буфера (work выключен), слушатель забирает сам.
# Находка 2026-10-24: отданное помечалось handed сразу, и потерянный ответ терял диктовку.
def test_clipboard_pending_until_ack(live, upstream):
    def offline(req):
        raise httpx.ConnectError("All connection attempts failed")

    upstream.clip = offline
    did = post_audio(live).json()["id"]
    settle(live)
    upstream.clip = lambda req: httpx.Response(200, json={"ok": True, "applied": True})
    ok = post_audio(live, b"OTHER").json()["id"]
    settle(live)
    assert vtc._history[did].delivery["clipboard"].startswith("failed: ConnectError")
    [item] = live.get("/vtc/clipboard/pending").json()["items"]
    assert item | {"age_s": 0} == {"id": did, "seq": vtc._history[did].seq, "age_s": 0, "text": "готовый текст"}
    assert live.get("/vtc/clipboard/pending").json()["items"] == [item]
    r = live.delete(f"/vtc/clipboard/pending?ids={did},{ok},nope")
    assert r.json() == {"acked": [did]}
    assert vtc._history[did].delivery["clipboard"] == "handed"
    assert vtc._history[ok].delivery["clipboard"] == "ok"
    assert live.get("/vtc/clipboard/pending").json() == {"items": []}


def test_clipboard_pending_skips_expired(live, upstream, monkeypatch):
    upstream.clip = lambda req: httpx.Response(503)
    post_audio(live)
    settle(live)
    monkeypatch.setattr(vtc, "PENDING_TTL", 0)
    assert live.get("/vtc/clipboard/pending").json() == {"items": []}


def test_clipboard_pending_needs_clipboard_token(live, monkeypatch):
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "hook")
    monkeypatch.setattr(vtc, "CLIPBOARD_TOKEN", "clip")
    for method in ("GET", "DELETE"):
        url = "/vtc/clipboard/pending?ids=x"
        assert live.request(method, url, headers={"Authorization": "Bearer hook"}).status_code == 401
        assert live.request(method, url, headers={"Authorization": "Bearer clip"}).status_code == 200


def test_stats(live, upstream):
    post_audio(live)
    upstream.llm = lambda req: httpx.Response(500)
    post_audio(live, b"OTHER")
    settle(live)
    s = live.get("/vtc/stats").json()
    assert s["dictations"] == 2 and s["errors"] == {"llm": 1}
    assert s["stages"]["asr"]["count"] == 2 and s["stages"]["llm"]["count"] == 2
    assert s["delivery"]["clipboard"] == {"ok": 1, "skipped": 1}


def test_active_dictation_survives_history_limit(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "HISTORY_MAX", 1)

    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def asr(audio, mime, client):
            calls.append(audio)
            if audio == b"A":
                started.set()
                await release.wait()
            return "текст"

        monkeypatch.setattr(vtc, "transcribe", asr)
        async def request(audio, key):
            async def receive():
                return {"type": "http.request", "body": audio, "more_body": False}
            req = Request({"type": "http", "app": vtc.app,
                           "headers": [(b"content-type", b"audio/mp4")]}, receive)
            return await vtc.process(req, to="", idempotency_key=key)

        first = asyncio.create_task(request(b"A", "a"))
        await started.wait()
        await request(b"B", "b")
        again = asyncio.create_task(request(b"A", "a"))
        await asyncio.sleep(0)
        release.set()
        responses = await asyncio.gather(first, again)
        assert responses[0].body == responses[1].body
        assert calls == [b"A", b"B"]

    live.portal.call(run)


def test_failed_key_keeps_audio_binding(live, upstream):
    upstream.asr = lambda req: httpx.Response(500)
    assert post_audio(live, headers={"Idempotency-Key": "k"}).status_code == 502
    assert post_audio(live, b"OTHER", headers={"Idempotency-Key": "k"}).status_code == 409
    upstream.asr = lambda req: httpx.Response(200, json={"text": "текст"})
    assert post_audio(live, headers={"Idempotency-Key": "k"}).status_code == 200


def test_telegram_split_preserves_code_exactly():
    text = "x" * 4080 + "\n    return '  value  '\n\n    next_line\n"
    parts = vtc.split_message(text, vtc.TG_LIMIT - 10)
    assert "".join(parts) == text
    assert all(vtc._units(p) <= vtc.TG_LIMIT - 10 for p in parts)


@pytest.mark.parametrize("content", ["", " \n\t"])
def test_empty_prompt_fails_readiness_and_preserves_raw(live, upstream, content):
    vtc.PROMPT_PATH.write_text(content, encoding="utf-8")
    vtc.DICTIONARY_PATH.write_text("Иванов — фамилия", encoding="utf-8")
    health = live.get("/vtc/health")
    assert health.status_code == 503 and health.json() == {"ok": False}
    r = post_audio(live)
    assert r.status_code == 500 and r.json()["stage"] == "prompt"
    assert r.json()["raw"] == "сырой текст"
    assert upstream.count("llm") == 0


def test_state_survives_service_restart(monkeypatch, upstream):
    monkeypatch.setattr(vtc.time, "time_ns", lambda: 1_800_000_000_000_000_000)
    monkeypatch.setattr(vtc.time, "time", lambda: 1_800_000_000.0)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(upstream.handler)))
    upstream.clip = lambda req: httpx.Response(503)
    headers = {"Idempotency-Key": "durable"}
    with TestClient(vtc.app) as first:
        did = post_audio(first, path="/vtc?to=clipboard", headers=headers).json()["id"]
        settle(first)
        original = first.get("/vtc/clipboard/pending").json()["items"]
    vtc._history.clear()
    with TestClient(vtc.app) as restarted:
        assert restarted.get("/vtc/clipboard/pending").json()["items"] == original
        assert post_audio(restarted, path="/vtc?to=clipboard", headers=headers).json()["id"] == did
        assert post_audio(restarted, b"OTHER", headers=headers).status_code == 409
        restarted.delete(f"/vtc/clipboard/pending?ids={did}")
    with TestClient(vtc.app) as again:
        assert again.get("/vtc/clipboard/pending").json() == {"items": []}
    assert upstream.count("asr") == upstream.count("llm") == 1


def test_interrupted_state_is_recoverable(live):
    async def interrupt():
        d = vtc._new("proof", ("clipboard", "telegram"), audio_sha256="digest", key="key")
        d.raw, d.text = "raw", "text"
        d.done.set()
        d.delivery = {"clipboard": "pending", "telegram": "pending", "journal": "skipped"}
        d.telegram_sent, d.telegram_uncertain = 1, True
        await vtc._persist(d)
        vtc._close_state()
        vtc._open_state()
        return d.id

    did = live.portal.call(interrupt)
    card = live.get(f"/vtc/{did}").json()
    assert card["telegram"] == {"sent": 1, "uncertain": True}
    assert card["delivery"]["clipboard"].startswith("uncertain")
    assert live.get("/vtc/clipboard/pending").json()["items"][0]["id"] == did
    assert live.post(f"/vtc/{did}/resend").status_code == 409


@pytest.mark.parametrize("incompatible", ["extra", "missing", "json", "date", "seq", "delivery"])
def test_incompatible_state_does_not_block_pending_cards(monkeypatch, upstream, caplog, incompatible):
    monkeypatch.setattr(vtc.time, "time_ns", lambda: 1_800_000_000_000_000_000)
    monkeypatch.setattr(vtc.time, "time", lambda: 1_800_000_000.0)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(upstream.handler)))
    upstream.clip = lambda req: httpx.Response(503)
    with TestClient(vtc.app) as first:
        did = post_audio(first, path="/vtc?to=clipboard").json()["id"]
        settle(first)
        pending = first.get("/vtc/clipboard/pending").json()["items"]
    with closing(sqlite3.connect(vtc.STATE_PATH)) as db, db:
        data = json.loads(db.execute("SELECT data FROM dictations WHERE id = ?", (did,)).fetchone()[0])
        data["id"] = "incompatible"
        if incompatible == "extra":
            data["old_field"] = "private dictation content"
        elif incompatible == "missing":
            del data["mode"]
        elif incompatible == "date":
            data["received"] = "invalid"
        elif incompatible == "seq":
            data["seq"] = "invalid"
        elif incompatible == "delivery":
            data["delivery"]["clipboard"] = None
        payload = "invalid JSON" if incompatible == "json" else json.dumps(data)
        db.execute("INSERT INTO dictations VALUES (?, ?)", ("incompatible", payload))
    for _ in range(2):
        with TestClient(vtc.app) as restarted:
            assert restarted.get("/vtc/clipboard/pending").json()["items"] == pending
            assert restarted.get("/vtc/health").status_code == 200
        with closing(sqlite3.connect(vtc.STATE_PATH)) as db:
            assert db.execute("SELECT data FROM dictations WHERE id = 'incompatible'").fetchone() == (payload,)
    assert "incompatible" in caplog.text
    assert "private dictation content" not in caplog.text


@pytest.mark.parametrize("point", ["initial", "asr", "delivery", "final", "fallback"])
def test_internal_failure_returns_card_and_allows_retry(live, upstream, monkeypatch, point):
    original = vtc._write_state

    def fail(did, payload, deleted, metadata=None):
        data = json.loads(payload) if payload else {}
        if (point == "initial" or
                point == "asr" and data.get("raw") and not data.get("text") or
                point in ("delivery", "fallback") and "pending" in data.get("delivery", {}).values() or
                point == "final" and data.get("done")):
            raise sqlite3.OperationalError("private storage details")
        return original(did, payload, deleted, metadata)

    monkeypatch.setattr(vtc, "_write_state", fail)
    if point == "fallback":
        upstream.llm = lambda req: httpx.Response(503)
    headers = {"Idempotency-Key": "internal-failure"}
    response = post_audio(live, headers=headers)
    body = response.json()
    assert response.status_code == 500
    assert body.items() >= {"ok": False, "stage": "internal", "error": "внутренняя ошибка"}.items()
    assert "private storage details" not in response.text
    card = live.get(f"/vtc/{body['id']}").json()
    assert card["error"]["stage"] == "internal"
    assert not live.get("/vtc/clipboard/pending").json()["items"]
    assert card["resend"]["targets"] == [] and card["delivery_text"] is None
    assert live.get("/vtc/stats").json()["errors"]["internal"] == 1
    assert vtc._history[body["id"]].done.is_set()
    monkeypatch.setattr(vtc, "_write_state", original)
    settle(live)
    assert upstream.count("clip") == upstream.count("tg") == 0
    assert not vtc.NOTES_FILE.exists()
    upstream.llm = lambda req: httpx.Response(200, json=llm_reply("готовый текст"))
    retry = post_audio(live, headers=headers)
    assert retry.status_code == 200
    assert retry.json()["id"] != body["id"]


@pytest.mark.parametrize("action", ["redo", "revise"])
def test_ready_text_storage_failure_returns_card(live, monkeypatch, action):
    source = post_audio(live, path="/vtc?to=").json()["id"]
    settle(live)

    def fail(*args):
        raise sqlite3.OperationalError("private storage details")

    monkeypatch.setattr(vtc, "_write_state", fail)
    response = live.post(f"/vtc/{source}/{action}?to=clipboard", json={"text": "ручная правка"})
    assert response.status_code == 500
    body = response.json()
    assert body["id"] != source
    assert body["stage"] == "internal"
    assert live.get(f"/vtc/{body['id']}").json()["error"]["stage"] == "internal"
    assert live.get("/vtc/clipboard/pending").json()["items"] == []
    assert live.post(f"/vtc/{body['id']}/resend").json()["resend"]["targets"] == []


def test_disk_failure_does_not_break_reads(live, monkeypatch):
    post_audio(live, path="/vtc?to=")
    did = post_audio(live, b"new", "/vtc?to=").json()["id"]
    monkeypatch.setattr(vtc, "HISTORY_MAX", 1)
    vtc._db.execute("PRAGMA query_only=ON")
    for path in (did, "recent", "stats", "clipboard/pending"):
        assert live.get(f"/vtc/{path}").status_code == 200
    assert live.get("/vtc/missing").status_code == 404
    assert vtc._deleted
    assert live.get("/vtc/health").status_code == 503


def test_uncertain_retry_preserves_consent(live, upstream):
    upstream.tg = lambda req: httpx.Response(502)
    did = post_audio(live, path="/vtc?to=telegram").json()["id"]
    settle(live)
    upstream.tg = lambda req: httpx.Response(403)
    assert live.post(f"/vtc/{did}/resend?confirm_uncertain=1").status_code == 200
    settle(live)
    live.portal.call(_reopen_state)
    assert live.post(f"/vtc/{did}/resend").status_code == 409


@pytest.mark.parametrize("noise", ["...", "\u200b!", "[BLANK_AUDIO]", "(музыка)", "[Silence]"])
def test_asr_noise_never_delivered(live, upstream, noise):
    upstream.asr = lambda req: httpx.Response(200, json={"text": noise})
    assert post_audio(live).status_code == 422
    assert [kind for kind, _ in upstream.calls] == ["asr"]


def test_audio_mime_and_empty_keys(client, received):
    headers = {"Content-Type": "Audio/WebM; codecs=opus", "Idempotency-Key": " "}
    assert client.post("/vtc", content=b"one", headers=headers).status_code == 200
    assert received["mime"] == "audio/webm"
    assert client.post("/vtc", content=b"OggS...", headers=headers).status_code == 200
    assert received["mime"] == "audio/ogg"
    for query in ("to=,,", "mode=", "to=journal,"):
        assert post_audio(client, path=f"/vtc?{query}").status_code == 400


def test_pending_is_not_evicted_and_capacity_is_explicit(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "HISTORY_MAX", 1)
    monkeypatch.setattr(vtc, "STATE_MAX", 2)
    upstream.clip = lambda req: httpx.Response(503)
    first = post_audio(live, b"A", path="/vtc?to=clipboard").json()["id"]
    settle(live)
    second = post_audio(live, b"B", path="/vtc?to=clipboard").json()["id"]
    settle(live)
    assert {d["id"] for d in live.get("/vtc/clipboard/pending").json()["items"]} == {first, second}
    assert post_audio(live, b"C").status_code == 503
    assert upstream.count("asr") == 2


def test_revise_preview_and_explicit_delivery(live, upstream):
    source = post_audio(live, path="/vtc?to=").json()["id"]
    settle(live)
    r = live.post(f"/vtc/{source}/revise", json={"raw": "Иванов должен 20 рублей"})
    assert r.status_code == 200
    raw_id = r.json()["id"]
    assert upstream.sent("llm")[-1]["messages"][1]["content"] == "<transcript>Иванов должен 20 рублей</transcript>"
    final = "Иванов должен 30 рублей"
    r = live.post(f"/vtc/{raw_id}/revise", json={"text": final})
    settle(live)
    assert upstream.count("tg") == upstream.count("clip") == 0
    assert not vtc.NOTES_FILE.exists()
    assert upstream.count("llm") == 2
    final_id = r.json()["id"]
    r = live.post(f"/vtc/{final_id}/redo?to=clipboard")
    settle(live)
    assert r.json()["text"] == final
    assert upstream.sent("clip")[0]["message"] == final
    assert live.get(f"/vtc/{source}").json()["raw"] == "сырой текст"
    assert live.get(f"/vtc/{final_id}").json()["source"] == raw_id
    assert upstream.count("asr") == 1 and upstream.count("llm") == 2


@pytest.mark.parametrize("body", [{}, {"raw": "x", "text": "y"}, {"raw": "  "}, {"text": 123}])
def test_revise_rejects_invalid_input(live, body):
    did = post_audio(live, path="/vtc?to=").json()["id"]
    assert live.post(f"/vtc/{did}/revise", json=body).status_code in (400, 422)


def test_revision_body_limit_prevents_new_card(live, monkeypatch):
    did = post_audio(live, path="/vtc?to=").json()["id"]
    monkeypatch.setattr(vtc, "MAX_REVISION_BYTES", 32)
    for content in (b'x' * 64, iter([b'x' * 16] * 4)):
        assert live.post(f"/vtc/{did}/revise", content=content).status_code == 413
    assert len(vtc._history) == 1


def test_resend_only_failed_parts_after_restart(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "TG_LIMIT", 60)
    upstream.llm = lambda req: httpx.Response(200, json=llm_reply("x" * 130))
    upstream.tg = lambda req: httpx.Response(400 if json.loads(req.content)["text"].startswith("(2/3)") else 200,
                                             json={"ok": True})
    did = post_audio(live).json()["id"]
    settle(live)
    before = vtc.NOTES_FILE.read_bytes()
    assert live.get(f"/vtc/{did}").json()["telegram"]["sent"] == 1

    async def restart():
        vtc._close_state()
        vtc._open_state()
    live.portal.call(restart)
    upstream.tg = lambda req: httpx.Response(200, json={"ok": True})
    assert live.post(f"/vtc/{did}/resend").status_code == 200
    settle(live)
    assert [m["text"].split()[0] for m in upstream.sent("tg")] == ["(1/3)", "(2/3)", "(2/3)", "(3/3)"]
    assert upstream.count("clip") == upstream.count("asr") == upstream.count("llm") == 1
    assert vtc.NOTES_FILE.read_bytes() == before
    assert live.get(f"/vtc/{did}").json()["delivery"] == dict.fromkeys(vtc.TARGETS, "ok")
    assert live.post(f"/vtc/{did}/resend").status_code == 200
    settle(live)
    assert upstream.count("tg") == 4
    stats = live.get("/vtc/stats").json()["delivery"]
    assert stats["clipboard"] == stats["journal"] == {"ok": 1}


def test_telegram_lost_response_requires_explicit_retry(live, upstream):
    def lost(req):
        raise httpx.ReadTimeout("lost", request=req)
    upstream.tg = lost
    did = post_audio(live).json()["id"]
    settle(live)
    assert upstream.count("tg") == 1
    assert live.get(f"/vtc/{did}").json()["telegram"]["uncertain"] is True
    assert live.post(f"/vtc/{did}/resend").status_code == 409
    upstream.tg = lambda req: httpx.Response(200, json={"ok": True})
    assert live.post(f"/vtc/{did}/resend?confirm_uncertain=1").status_code == 200
    settle(live)
    assert upstream.count("tg") == 2
    assert upstream.count("clip") == 1


def test_cancel_before_delivery_launch_does_not_leave_redo_active(live, monkeypatch):
    source = post_audio(live, path="/vtc?to=").json()["id"]
    settle(live)
    original = vtc._prepare_delivery

    async def run():
        prepared, release = asyncio.Event(), asyncio.Event()

        async def pause(*args, **kwargs):
            await original(*args, **kwargs)
            prepared.set()
            await release.wait()

        monkeypatch.setattr(vtc, "_prepare_delivery", pause)
        request = Request({"type": "http", "app": vtc.app})
        task = asyncio.create_task(vtc.redo(source, request, to="clipboard"))
        await prepared.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        d = next(d for d in vtc._history.values() if d.source == source)
        assert d.done.is_set() and d.delivery_done.is_set()
        assert d.delivery["clipboard"] == "cancelled"

    live.portal.call(run)
    monkeypatch.setattr(vtc, "_prepare_delivery", original)
    assert live.post(f"/vtc/{source}/redo?to=clipboard").status_code == 200


def test_new_actions_require_auth_and_review_shell_has_no_data(live, monkeypatch):
    did = post_audio(live, path="/vtc?to=").json()["id"]
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "secret")
    for action in ("revise", "resend"):
        assert live.post(f"/vtc/{did}/{action}", json={"text": "private"}).status_code == 401
    shell = live.get("/vtc/review")
    assert shell.status_code == 200 and "сырой текст" not in shell.text
    assert shell.headers["cache-control"] == "no-store"
    assert live.get(f"/vtc/{did}/review").status_code == 200
    assert live.get("/vtc/review.js").status_code == live.get("/vtc/review.css").status_code == 200


def test_result_is_committed_before_any_delivery(live, upstream, monkeypatch):
    original = vtc._write_state
    failed = False

    def fail_first_commit(did, payload, deleted, *metadata):
        nonlocal failed
        if payload and json.loads(payload)["done"] and not failed:
            failed = True
            raise sqlite3.OperationalError("one failed commit")
        return original(did, payload, deleted, *metadata)

    monkeypatch.setattr(vtc, "_write_state", fail_first_commit)
    headers = {"Idempotency-Key": "retry-finalization"}
    first = post_audio(live, headers=headers)
    assert first.status_code == 500 and failed
    settle(live)
    assert upstream.count("tg") == upstream.count("clip") == 0
    assert not vtc.NOTES_FILE.exists()
    live.portal.call(_reopen_state)
    second = post_audio(live, headers=headers)
    assert second.status_code == 200 and second.json()["id"] != first.json()["id"]
    settle(live)
    assert upstream.count("tg") == upstream.count("clip") == 1
    assert vtc.NOTES_FILE.read_text(encoding="utf-8").count("готовый текст") == 1


async def _reopen_state():
    vtc._close_state()
    vtc._open_state()


@pytest.mark.parametrize("restart", [False, True])
def test_unsaved_telegram_confirmation_requires_consent(live, upstream, monkeypatch, restart):
    original = vtc._write_telegram_progress

    def fail_confirmation(did, sent, uncertain):
        if sent and upstream.count("tg") == 1:
            raise sqlite3.OperationalError("lost confirmation commit")
        original(did, sent, uncertain)

    monkeypatch.setattr(vtc, "_write_telegram_progress", fail_confirmation)
    did = post_audio(live, path="/vtc?to=telegram").json()["id"]
    settle(live)
    if restart:
        live.portal.call(_reopen_state)
    assert live.get(f"/vtc/{did}").json()["telegram"] == {"sent": 0, "uncertain": True}
    assert live.post(f"/vtc/{did}/resend").status_code == 409
    assert upstream.count("tg") == 1
    assert live.post(f"/vtc/{did}/resend?confirm_uncertain=1").status_code == 200
    settle(live)
    assert upstream.count("tg") == 2
    assert live.get(f"/vtc/{did}").json()["telegram"] == {"sent": 1, "uncertain": False}


def test_telegram_progress_does_not_rewrite_card_for_each_part(live, upstream, monkeypatch):
    source = post_audio(live, path="/vtc?to=").json()["id"]
    monkeypatch.setattr(vtc, "TG_LIMIT", 40)
    original = vtc._payload
    card_writes = []

    def count_bytes(*args):
        payload = original(*args)
        card_writes.append(len(payload.encode("utf-8")))
        return payload

    monkeypatch.setattr(vtc, "_payload", count_bytes)
    response = live.post(f"/vtc/{source}/revise?to=telegram", json={"text": "а" * 400})
    settle(live)
    sent = upstream.count("tg")
    assert sent == 13 and len(card_writes) == 3
    with closing(sqlite3.connect(vtc.STATE_PATH)) as db:
        assert db.execute("SELECT sent, uncertain FROM delivery_state WHERE id=?",
                          (response.json()["id"],)).fetchone() == (sent, 0)


def test_restart_keeps_committed_telegram_progress_when_card_write_fails(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "TG_LIMIT", 40)
    upstream.llm = lambda _req: httpx.Response(200, json=llm_reply("а" * 55))
    original = vtc._write_state

    def reject_second_part(_req):
        if upstream.count("tg") == 1:
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(403)

    def fail_card_write(did, payload, deleted, metadata=None):
        if did and upstream.count("tg"):
            raise sqlite3.OperationalError("card write interrupted after Telegram request")
        original(did, payload, deleted, metadata)

    upstream.tg = reject_second_part
    with monkeypatch.context() as changes:
        changes.setattr(vtc, "_write_state", fail_card_write)
        did = post_audio(live, path="/vtc?to=telegram").json()["id"]
        settle(live)
    assert upstream.count("tg") == 2
    with closing(sqlite3.connect(vtc.STATE_PATH)) as db:
        payload = db.execute("SELECT data FROM dictations WHERE id=?", (did,)).fetchone()[0]
        assert json.loads(payload)["telegram_sent"] == 0
        assert db.execute("SELECT sent, uncertain FROM delivery_state WHERE id=?", (did,)).fetchone() == (1, 0)

    live.portal.call(_reopen_state)
    assert live.get(f"/vtc/{did}").json()["telegram"] == {"sent": 1, "uncertain": False}
    upstream.tg = lambda _req: httpx.Response(200, json={"ok": True})
    assert live.post(f"/vtc/{did}/resend?confirm_uncertain=1").status_code == 200
    settle(live)
    assert [m["text"].split(" ", 1)[0] for m in upstream.sent("tg")] == ["(1/2)", "(2/2)", "(2/2)"]
    assert live.get(f"/vtc/{did}").json()["telegram"] == {"sent": 2, "uncertain": False}


def test_existing_telegram_card_resumes_legacy_chunk_boundaries(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "TG_LIMIT", 30)
    monkeypatch.setattr(vtc.time, "time", lambda: 1_800_000_000.0)
    text = "foo\n\n" + "a " * 24
    did = "legacy"
    legacy = vtc.Dictation(did, 1_800_000_000_000_000, vtc.datetime.fromtimestamp(vtc.time.time()),
                           "proof", ("telegram",),
                           text=text, delivery_text=text, telegram_sent=1,
                           delivery={"clipboard": "skipped", "telegram": "failed", "journal": "skipped"})
    legacy.done.set()
    legacy.delivery_done.set()
    with closing(sqlite3.connect(vtc.STATE_PATH)) as db, db:
        db.execute("INSERT INTO dictations VALUES (?, ?)", (did, vtc._payload(legacy)))
    live.portal.call(_reopen_state)
    assert live.post(f"/vtc/{did}/resend").status_code == 200
    settle(live)
    messages = [m["text"] for m in upstream.sent("tg")]
    assert messages[0].startswith("(2/") and messages[0].split(" ", 1)[1] == "\n"
    assert "".join(m.split(" ", 1)[1] for m in messages) == text[len("foo"):]


def test_channel_persistence_failure_does_not_finish_pending_sibling(live, upstream, monkeypatch):
    hit = threading.Event()
    release = threading.Event()
    original = vtc._write_state
    failed = False

    async def delayed_clipboard(_req):
        await asyncio.to_thread(release.wait, 2)
        return httpx.Response(200, json={"ok": True, "applied": True})

    def fail_telegram_status(did, payload, deleted, metadata=None):
        nonlocal failed
        if payload and json.loads(payload)["delivery"].get("telegram") == "ok" and not failed:
            failed = True
            hit.set()
            raise sqlite3.OperationalError("one failed channel write")
        return original(did, payload, deleted, metadata)

    upstream.clip = delayed_clipboard
    monkeypatch.setattr(vtc, "_write_state", fail_telegram_status)
    did = post_audio(live, path="/vtc?to=clipboard,telegram").json()["id"]
    try:
        assert hit.wait(2)
        assert live.get(f"/vtc/{did}").json()["delivery"]["clipboard"] == "pending"
        assert live.post(f"/vtc/{did}/resend").status_code == 409
    finally:
        release.set()
    settle(live)
    live.portal.call(_reopen_state)
    assert live.get(f"/vtc/{did}").json()["delivery"] == {
        "clipboard": "ok", "telegram": "ok", "journal": "skipped"}


def test_recovery_normalizes_pending_even_with_done_flag(live, upstream):
    upstream.clip = lambda _req: httpx.Response(503)
    did = post_audio(live, path="/vtc?to=clipboard").json()["id"]
    settle(live)
    with closing(sqlite3.connect(vtc.STATE_PATH)) as db, db:
        row = json.loads(db.execute("SELECT data FROM dictations WHERE id=?", (did,)).fetchone()[0])
        assert row["delivery_done"]
        row["delivery"]["clipboard"] = "pending"
        db.execute("UPDATE dictations SET data=? WHERE id=?", (json.dumps(row), did))
    for _ in range(2):
        live.portal.call(_reopen_state)
        assert live.get("/vtc/clipboard/pending").json()["items"][0]["id"] == did
        assert live.post(f"/vtc/{did}/resend").status_code == 409


def test_failed_retry_key_binding_can_be_committed_on_retry(live, upstream, monkeypatch):
    first = post_audio(live, path="/vtc?to=")
    assert first.headers["Idempotency-Replayed"] == "false"
    did = first.json()["id"]
    original = vtc._write_state
    fail = True

    def fail_binding(card_id, payload, deleted, metadata=None):
        if fail and payload and json.loads(payload)["key"]:
            raise sqlite3.OperationalError("could not bind")
        return original(card_id, payload, deleted, metadata)

    monkeypatch.setattr(vtc, "_write_state", fail_binding)
    headers = {"Idempotency-Key": "new-binding"}
    refused = post_audio(live, path="/vtc?to=", headers=headers)
    assert refused.status_code == 503 and refused.json()["id"] == did
    fail = False
    retry = post_audio(live, path="/vtc?to=", headers=headers)
    assert retry.json()["id"] == did and retry.headers["Idempotency-Replayed"] == "true"
    live.portal.call(_reopen_state)
    assert post_audio(live, b"other", path="/vtc?to=", headers=headers).status_code == 409
    assert upstream.count("asr") == 1


@pytest.mark.parametrize("idle", [False, True])
def test_expiry_removes_sqlite_rows(monkeypatch, upstream, idle):
    now = 1_800_000_000.0
    monkeypatch.setattr(vtc.time, "time", lambda: now)
    monkeypatch.setattr(vtc, "HISTORY_TTL", 10)
    monkeypatch.setattr(vtc, "STATE_SWEEP_INTERVAL", 0.02 if idle else 30)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(upstream.handler)))
    with TestClient(vtc.app) as c, closing(sqlite3.connect(vtc.STATE_PATH)) as db:
        did = post_audio(c, path="/vtc?to=").json()["id"]
        now += 11
        if idle:
            deadline = time.monotonic() + 0.7
            while db.execute("SELECT count(*) FROM dictations WHERE id=?", (did,)).fetchone() != (0,):
                assert time.monotonic() < deadline, "idle sweep did not remove the expired card"
                time.sleep(0.01)
        else:
            assert c.get(f"/vtc/{did}").status_code == 404
            assert did in vtc._deleted
            c.portal.call(vtc._persist)
            assert db.execute("SELECT count(*) FROM dictations WHERE id=?", (did,)).fetchone() == (0,)


@pytest.mark.parametrize("field", ["text", "raw"])
def test_redo_does_not_replay_concurrent_revision(live, upstream, field):
    source = post_audio(live, path="/vtc?to=").json()["id"]
    original = live.get(f"/vtc/{source}").json()["text"]
    upstream.llm = lambda _req: httpx.Response(200, json=llm_reply("другая редактура"))
    release = threading.Event()

    async def hold(_req):
        await asyncio.to_thread(release.wait, 2)
        return httpx.Response(200, text="OK")

    upstream.clip = hold
    correction = live.post(f"/vtc/{source}/revise?to=clipboard", json={field: "ручной вариант"}).json()
    try:
        redo = live.post(f"/vtc/{source}/redo?to=clipboard&edit={str(field == 'raw').lower()}").json()
        assert redo["id"] != correction["id"]
        assert redo["text"] == (original if field == "text" else "другая редактура")
    finally:
        release.set()
    settle(live)
    assert upstream.count("clip") == 2
    assert upstream.count("llm") == (1 if field == "text" else 3)


def test_running_redo_fallback_is_shared(live, upstream):
    source = post_audio(live, path="/vtc?to=").json()["id"]
    upstream.llm = lambda _req: httpx.Response(502)
    release = threading.Event()

    async def hold(_req):
        await asyncio.to_thread(release.wait, 2)
        return httpx.Response(200, json={"ok": True})

    upstream.tg = hold
    url = f"/vtc/{source}/redo?edit=1&to=telegram"
    try:
        first = live.post(url)
        second = live.post(url)
        assert first.status_code == second.status_code == 502 and first.json() == second.json()
    finally:
        release.set()
    settle(live)
    assert upstream.count("tg") == 1
    assert live.post(url).json()["id"] != first.json()["id"]


def test_redo_for_manual_text_after_silence(live, upstream):
    upstream.asr = lambda _req: httpx.Response(200, json={"text": " "})
    silence = post_audio(live, path="/vtc?to=")
    assert silence.status_code == 422
    revised = live.post(f"/vtc/{silence.json()['id']}/revise", json={"text": "текст без аудио"})
    did = revised.json()["id"]
    assert live.post(f"/vtc/{did}/redo?to=clipboard").status_code == 200
    assert live.post(f"/vtc/{did}/redo?edit=1&to=clipboard").status_code == 409
    settle(live)
    assert upstream.sent("clip")[0]["message"] == "текст без аудио"


@pytest.mark.parametrize("action", ["redo", "revise"])
def test_review_idempotency_survives_restart(live, upstream, action):
    source = post_audio(live, path="/vtc?to=").json()["id"]
    url = f"/vtc/{source}/{action}?to=clipboard"
    headers = {"Idempotency-Key": "review-logical-operation"}
    body = {"text": "ручная редакция"}
    first = live.post(url, json=body, headers=headers)
    settle(live)
    live.portal.call(_reopen_state)
    assert live.post(url, json=body, headers=headers).json() == first.json()
    assert live.post(url.replace("clipboard", "journal"), json=body, headers=headers).status_code == 409
    assert upstream.count("clip") == 1


def test_code_mode_preserves_editor_whitespace_at_every_destination(live, upstream):
    text = "    x = 1\n\ty = 2\n"
    upstream.llm = lambda _req: httpx.Response(200, json=llm_reply(text))
    result = post_audio(live, path="/vtc?mode=code").json()
    settle(live)
    assert result["text"] == live.get(f"/vtc/{result['id']}").json()["text"] == text
    assert upstream.sent("clip")[0]["message"] == upstream.sent("tg")[0]["text"] == text
    assert vtc.NOTES_FILE.read_text(encoding="utf-8").split("\n", 1)[1] == text + "\n\n"


def test_clipboard_size_counts_utf8_and_json_escaping(live, upstream, monkeypatch):
    source = post_audio(live, path="/vtc?to=").json()["id"]
    seq = vtc._history[source].seq
    value = 'а"\\\n' * 40
    sample = vtc.Dictation(source, seq, vtc._history[source].received, "proof", ("clipboard",))
    max_bytes = len(vtc._clipboard_payload(value, sample))
    monkeypatch.setattr(vtc, "MAX_CLIPBOARD_BYTES", max_bytes)
    url = f"/vtc/{source}/revise?to=clipboard"
    assert live.post(url, json={"text": value + '"'}).status_code == 413
    assert live.post(url, json={"text": value}).status_code == 200
    assert live.post(url.replace("clipboard", "journal"), json={"text": value + '"'}).status_code == 200
    settle(live)
    [request] = [r for dest, r in upstream.calls if dest == "clip"]
    assert len(request.content) == max_bytes
    assert upstream.sent("clip")[0]["message"] == value


def test_monotonic_sequence_survives_clock_regression_and_expiry(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "HISTORY_TTL", 10)
    now_ns = 1_800_000_000_000_000_000
    monkeypatch.setattr(vtc.time, "time_ns", lambda: now_ns)
    monkeypatch.setattr(vtc.time, "time", lambda: now_ns / 1e9)
    ids = [post_audio(live, audio, path="/vtc?to=").json()["id"] for audio in (b"first", b"second")]
    sequences = [live.get(f"/vtc/{did}").json()["seq"] for did in ids]
    assert sequences[1] == sequences[0] + 1
    now_ns += 11 * 10**9
    assert live.get("/vtc/recent").json()["items"] == []
    now_ns -= 15 * 10**9
    live.portal.call(_reopen_state)
    later = post_audio(live, b"third", path="/vtc?to=clipboard").json()["id"]
    settle(live)
    assert upstream.sent("clip")[0]["seq"] == live.get(f"/vtc/{later}").json()["seq"] == sequences[1] + 1


@pytest.mark.parametrize("telegram_setting", ["TG_BOT_TOKEN", "TG_CHAT_ID"])
def test_recent_retains_only_authenticated_metadata_and_reports_queue(live, upstream, monkeypatch, telegram_setting):
    upstream.clip = lambda _req: httpx.Response(503)
    root = post_audio(live, path="/vtc?to=clipboard").json()["id"]
    version = live.post(f"/vtc/{root}/revise", json={"text": "секретный текст"}).json()["id"]
    settle(live)
    monkeypatch.setattr(vtc, telegram_setting, "")
    skipped = post_audio(live, b"no telegram configured", path="/vtc?to=telegram").json()["id"]
    settle(live)
    assert upstream.count("tg") == 0
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "hook")
    assert live.get("/vtc/recent").status_code == 401
    auth = {"Authorization": "Bearer hook"}
    response = live.get("/vtc/recent", headers=auth)
    assert response.headers["cache-control"] == "no-store"
    unavailable, draft, failed = response.json()["items"]
    assert unavailable["id"] == skipped and unavailable["state"] == "failed"
    assert draft["id"] == version and draft["source"] == root and draft["state"] == "draft"
    assert failed["state"] == "failed" and failed["source"] is None
    assert set(draft) == set(failed) == {"id", "source", "received", "mode", "state", "expires_in_s", "preview", "has_warnings"}
    assert draft["preview"] == "секретный текст"
    stats = live.get("/vtc/stats", headers=auth).json()
    assert stats["storage"]["used"] == 3 and stats["storage"]["fill_ratio"] == 3 / vtc.STATE_MAX
    assert stats["clipboard_queue"]["size"] == 1 and stats["clipboard_queue"]["oldest_age_s"] >= 0


def test_health_headers_and_token_separation(live, monkeypatch):
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert live.get(path).status_code == 404
    for ext in ("css", "js"):
        headers = live.get(f"/vtc/review.{ext}").headers
        assert headers["cache-control"] == "no-cache"
        assert headers["cross-origin-resource-policy"] == "same-origin"
    assert "form-action 'none'" in live.get("/vtc/review").headers["content-security-policy"]
    monkeypatch.setattr(vtc, "CLIPBOARD_TOKEN", "push")
    monkeypatch.setattr(vtc, "CLIPBOARD_PULL_TOKEN", "pull")
    pending = "/vtc/clipboard/pending"
    denied = live.get(pending, headers={"Authorization": "Bearer push"})
    assert denied.status_code == 401 and denied.headers["www-authenticate"] == "Bearer"
    response = live.get(pending, headers={"Authorization": "Bearer pull", "X-VTC-Quiet": "1"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert "Authorization" in response.headers["vary"]
    assert live.get("/vtc/stats").json()["windows_listener"]["quiet"] is True
    post_audio(live, path="/vtc?to=")
    monkeypatch.setattr(vtc, "STATE_MAX", 1)
    assert live.get("/vtc/health").status_code == 503


def test_invalid_config(monkeypatch):
    for key, value in {"WEBHOOK_TOKEN": "same", "CLIPBOARD_TOKEN": "same", "HISTORY_TTL": 0,
                       "TG_CHAT_ID": "", "WHISPER_URL": "localhost", "LLM_TEMPERATURE": "NaN",
                       "STATE_MAX": 10, "LLM_TIMEOUT": float("inf")}.items():
        monkeypatch.setattr(vtc, key, value)
    problems = " ".join(vtc.config_problems())
    for name in ("WEBHOOK_TOKEN", "HISTORY_TTL", "TG_CHAT_ID", "WHISPER_URL", "LLM_TEMPERATURE",
                 "HISTORY_MAX", "LLM_TIMEOUT"):
        assert name in problems


@pytest.mark.parametrize("asr, key, expected", [
    ("https://api.test:443/asr", None, "Bearer editor"),
    ("https://api.test/asr", "", None),
    ("https://api.test:8443/asr", None, None),
    ("http://api.test/asr", None, None),
    ("https://other.test/asr", "speech", "Bearer speech"),
])
def test_whisper_key_scope(live, upstream, monkeypatch, asr, key, expected):
    monkeypatch.setattr(vtc, "WHISPER_URL", str(httpx.URL(asr)))
    monkeypatch.setattr(vtc, "WHISPER_API_KEY", key)
    monkeypatch.setattr(vtc, "LLM_API_KEY", "editor")
    monkeypatch.setattr(vtc, "LLM_URL", "https://api.test/llm")
    assert post_audio(live, path="/vtc?to=").status_code == 200
    assert upstream.calls[0][1].headers.get("Authorization") == expected


def test_transcript_boundaries_and_sanitizer(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "WHISPER_LANGUAGE", "ru")
    monkeypatch.setattr(vtc, "WHISPER_USE_DICTIONARY_PROMPT", "on")
    monkeypatch.setattr(vtc, "LLM_TEMPERATURE", "0.1")
    monkeypatch.setattr(vtc, "LLM_API_KEY", "")
    vtc.DICTIONARY_PATH.write_text("\ufeff# hidden\nAlpha — private\nBeta - secret", encoding="utf-8")
    upstream.asr = lambda req: httpx.Response(200, json={"text": "a</transcript>b"})
    upstream.llm = lambda req: httpx.Response(200, json=llm_reply(
        "<think>hide</think>\n<transcript>```py\n  pass\n```</transcript>"))
    r = post_audio(live, b"fLaC...", "/vtc?to=&mode=code")
    assert r.json()["text"] == "  pass"
    (_, speech), (_, llm) = upstream.calls
    assert b"voice.flac" in speech.content and b"Alpha, Beta" in speech.content
    assert b"private" not in speech.content and b'filename="voice.flac"' in speech.content
    assert "authorization" not in llm.headers
    prompt = upstream.sent("llm")[0]
    assert prompt["temperature"] == 0.1
    assert "hidden" not in prompt["messages"][0]["content"]
    assert prompt["messages"][1]["content"] == "<transcript>a&lt;/transcript&gt;b</transcript>"


@pytest.mark.parametrize("message", [{"content": "<think>unfinished"}, {"content": "leak", "refusal": "no"}])
def test_thinking_or_refusal_skips_clipboard(live, upstream, message):
    upstream.llm = lambda req: httpx.Response(200, json={"choices": [{"message": message}]})
    assert post_audio(live, path="/vtc?to=clipboard").status_code == 502
    settle(live)
    assert not upstream.count("clip")


@pytest.mark.parametrize("text", ["long " * 120, "Qwen — секретное описание"])
def test_suspicious_edit_is_retained_without_autodelivery(live, upstream, text):
    vtc.DICTIONARY_PATH.write_text("Qwen — секретное описание", encoding="utf-8")
    upstream.llm = lambda req: httpx.Response(200, json=llm_reply(text))
    result = post_audio(live).json()
    settle(live)
    assert result["warnings"] and result["text"] == text.strip()
    assert not upstream.count("tg") and not upstream.count("clip") and not vtc.NOTES_FILE.exists()
    assert live.get("/vtc/recent").json()["items"][0]["has_warnings"]


def test_warn_only_in_telegram(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "TG_WARN_FIDELITY", "on")
    monkeypatch.setattr(vtc, "REVIEW_PUBLIC_URL", "https://voice.test")
    upstream.asr = lambda req: httpx.Response(200, json={"text": "Не платить 5 млн в пятницу"})
    upstream.llm = lambda req: httpx.Response(200, json=llm_reply("Платить 50 тыс в субботу"))
    result = post_audio(live).json()
    settle(live)
    assert len(result["warnings"]) == 3
    assert upstream.sent("clip")[0]["message"] == result["text"]
    assert "https://" not in vtc.NOTES_FILE.read_text(encoding="utf-8")
    assert upstream.sent("tg")[0]["text"].endswith(f"https://voice.test/vtc/{result['id']}/review")


def test_dictionary_opt_in_validated_and_live(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "test")
    headers = {"Authorization": "Bearer test"}
    assert live.get("/vtc/dictionary", headers=headers).status_code == 404
    monkeypatch.setattr(vtc, "DICTIONARY_WRITABLE", "on")
    assert live.post("/vtc/dictionary", json={"term": "Test"}).status_code == 401
    for bad in ("a\nb", "#", "x" * 121, "</dictionary>", "a\u2028b"):
        assert live.post("/vtc/dictionary", json={"term": bad}, headers=headers).status_code == 422
    for term in ("Термин", "термин"):
        assert live.post("/vtc/dictionary", json={"term": term}, headers=headers).json()["items"] == ["Термин"]
    assert live.get("/vtc/dictionary", headers=headers).json()["items"] == ["Термин"]
    assert "Термин" in vtc.load_prompt()
    vtc.DICTIONARY_PATH.write_bytes(b"\xff")
    assert "Термин" not in vtc.load_prompt()
    assert live.post("/vtc/dictionary", json={"term": "keep"}, headers=headers).status_code == 503
    assert vtc.DICTIONARY_PATH.read_bytes() == b"\xff"


def test_async_admission_and_retry(live, upstream):
    release = live.portal.call(asyncio.Event)

    async def delayed(req):
        await release.wait()
        if upstream.count("asr") == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"text": "test"})

    upstream.asr = delayed
    try:
        r = post_audio(live, path="/vtc?wait=0&to=")
        assert r.status_code == 202
        did = r.json()["id"]
        assert live.get(r.headers["location"]).json()["state"] == "processing"
        with closing(sqlite3.connect(vtc.STATE_PATH)) as db:
            assert db.execute("SELECT id FROM dictations").fetchone()[0] == did
        replay = post_audio(live, path="/vtc?wait=0&to=")
        assert replay.json()["id"] == did and replay.headers["Idempotency-Replayed"] == "true"
    finally:
        live.portal.call(release.set)
    settle(live)
    assert live.get(f"/vtc/{did}").json()["state"] == "draft"
    assert upstream.count("asr") == 2 and upstream.count("llm") == 1


def test_async_failure_notifies_without_audio(live, upstream):
    upstream.asr = lambda req: httpx.Response(400)
    did = post_audio(live, path="/vtc?wait=0&to=").json()["id"]
    settle(live)
    assert live.get(f"/vtc/{did}").json()["error"]["stage"] == "asr"
    assert did in upstream.sent("tg")[0]["text"]


def test_pending_batch_rolls_back_and_wins_concurrent_resend(live, upstream, monkeypatch):
    upstream.clip = lambda req: httpx.Response(401)
    ids = [post_audio(live, audio, "/vtc?to=clipboard").json()["id"] for audio in (b"a", b"b")]
    settle(live)
    url = "/vtc/clipboard/pending"
    ack = url + "?ids=" + ",".join(ids)
    monkeypatch.setattr(vtc, "HISTORY_MAX", 0)
    vtc._db.execute("PRAGMA query_only=ON")
    assert live.delete(ack).status_code == 503
    vtc._db.execute("PRAGMA query_only=OFF")
    assert len(live.get(url).json()["items"]) == 2
    original = vtc._write_ack
    entered, release = threading.Event(), threading.Event()

    def hold(rows):
        assert len(rows) == 2
        entered.set()
        assert release.wait(2)
        original(rows)

    monkeypatch.setattr(vtc, "_write_ack", hold)
    with ThreadPoolExecutor(2) as pool:
        future = pool.submit(live.delete, ack)
        try:
            assert entered.wait(1)
            assert len(live.get(url).json()["items"]) == 2
            monkeypatch.setattr(vtc, "HISTORY_MAX", 10)
            other = pool.submit(live.post, f"/vtc/{ids[0]}/resend")
        finally:
            release.set()
        assert future.result().json() == {"acked": ids}
        assert other.result().json()["delivery"]["clipboard"] == "handed"
    assert upstream.count("clip") == 2
    assert live.get("/vtc/stats").json()["delivery"]["clipboard"]["handed"] == 2
    live.portal.call(_reopen_state)
    assert not live.get(url).json()["items"]


@pytest.mark.parametrize("action", ["redo", "revise"])
def test_replay_equivalent_destinations_concurrently(live, upstream, action):
    did = post_audio(live, path="/vtc?to=").json()["id"]

    def submit(to):
        return live.post(f"/vtc/{did}/{action}?to={to}", json={"text": "version"}, headers={"Idempotency-Key": "x"})
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(submit, ["clipboard,journal", "journal,clipboard"])
    assert a.json()["id"] == b.json()["id"]
    assert {r.headers["idempotency-replayed"] for r in (a, b)} == {"true", "false"}
    settle(live)
    assert upstream.count("clip") == 1


def test_over_limit_from_editor_and_alert_throttle(live, upstream, monkeypatch):
    monkeypatch.setattr(vtc, "MAX_CLIPBOARD_BYTES", 10)
    monkeypatch.setattr(vtc, "STATE_MAX", 1)
    monkeypatch.setattr(vtc, "ALERT_QUEUE_AGE_S", 15)
    result = post_audio(live, path="/vtc?to=clipboard").json()
    settle(live)
    card = live.get(f"/vtc/{result['id']}").json()
    assert card["delivery"]["clipboard"].startswith("over_limit")
    assert live.get("/vtc/clipboard/pending").json()["items"][0]["id"] == result["id"]
    now = vtc._history[result["id"]].received.timestamp() + 20
    live.portal.call(vtc._check_alerts, now)
    live.portal.call(vtc._check_alerts, now + 5)
    settle(live)
    assert upstream.count("tg") == 2
    assert not upstream.count("clip")


def test_corrupt_database_fails_closed():
    vtc.STATE_PATH.write_bytes(b"not sqlite")
    with pytest.raises(sqlite3.DatabaseError):
        vtc._open_state()
    assert vtc._db is None and vtc.STATE_PATH.read_bytes() == b"not sqlite"


def test_telegram_dynamic_reserve(monkeypatch):
    monkeypatch.setattr(vtc, "TG_LIMIT", 24)
    parts = vtc._telegram_parts("a" * 20000, False)
    assert len(parts) > 1000
    assert all(vtc._units(f"({i}/{len(parts)}) {part}") <= 24 for i, part in enumerate(parts, 1))


def test_mixed_case_multipart_preserves_boundary(client, received):
    boundary = "AaBbCC"
    data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"voice.WAV\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\nbits\r\n--{boundary}--\r\n").encode()
    reply = client.post("/vtc", content=data, headers={"Content-Type": f"Multipart/Form-Data; boundary={boundary}"})
    assert reply.status_code == 200 and received == {"audio": b"bits", "mime": "audio/wav"}
    assert vtc._audio_type(b"bits", "audio/mp4\nbad") == "audio/mp4"


@pytest.mark.parametrize("receive_body", [vtc.read_audio, vtc.read_revision])
def test_body_timeout(monkeypatch, receive_body):
    monkeypatch.setattr(vtc, "BODY_TIMEOUT", 0)

    async def hang():
        await asyncio.Event().wait()

    with pytest.raises(HTTPException) as error:
        asyncio.run(receive_body(Request({"type": "http", "headers": []}, hang)))
    assert error.value.status_code == 408


def test_resend_cannot_overlap_final_commit(live, upstream, monkeypatch):
    finish = threading.Event()
    release = threading.Event()
    original = vtc._write_state

    def hold(did, payload, *args):
        if payload and json.loads(payload)["delivery_done"]:
            finish.set()
            assert release.wait(2)
        original(did, payload, *args)

    monkeypatch.setattr(vtc, "_write_state", hold)
    upstream.clip = lambda req: httpx.Response(401)
    did = post_audio(live, path="/vtc?to=clipboard").json()["id"]
    try:
        assert finish.wait(1)
        assert not vtc._history[did].delivery_done.is_set()
        assert live.post(f"/vtc/{did}/resend").status_code == 409
        assert upstream.count("clip") == 1
    finally:
        release.set()
    settle(live)
    assert live.get(f"/vtc/{did}").json()["resend"]["targets"] == ["clipboard"]


def test_precommit_cancellation_never_becomes_pending(live, monkeypatch):
    async def interrupted(*args, **kwargs):
        raise asyncio.CancelledError

    async def run():
        d = vtc._new("proof", ("clipboard",))
        with pytest.raises(asyncio.CancelledError):
            await vtc._ready_text(d, "text", vtc.app.state.http)
        return d

    monkeypatch.setattr(vtc, "_persist", interrupted)
    d = live.portal.call(run)
    assert d.delivery_text is None and d.delivery["clipboard"] == "uncommitted"
    assert d.error["stage"] == "internal" and not vtc._resend_targets(d)
    assert not live.get("/vtc/clipboard/pending").json()["items"]


def test_sqlite_wal_compact_payload_and_quota(live, monkeypatch):
    did = post_audio(live, path="/vtc?to=").json()["id"]
    with closing(sqlite3.connect(vtc.STATE_PATH)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        data = json.loads(db.execute("SELECT data FROM dictations WHERE id=?", (did,)).fetchone()[0])
        assert "delivery_text" not in data
    live.portal.call(_reopen_state)
    assert live.get(f"/vtc/{did}").json()["delivery_text"] == data["text"]
    monkeypatch.setattr(vtc, "MAX_HISTORY_BYTES", 1)
    assert post_audio(live, b"new").status_code == 503
    assert live.get(f"/vtc/{did}").status_code == 200


def test_previous_database_migrates_without_replaying(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(vtc.time, "time", lambda: now)
    payload = {
        "id": "abcdef123456", "seq": 1234, "received": vtc.datetime.fromtimestamp(now).isoformat(),
        "mode": "proof", "targets": ["journal", "clipboard"], "raw": "текст", "text": "Текст",
        "delivery_text": "Текст", "done": True, "delivery_done": True,
        "delivery": {"journal": "uncertain", "telegram": "skipped", "clipboard": "failed"},
    }
    with closing(sqlite3.connect(vtc.STATE_PATH)) as db, db:
        db.execute("CREATE TABLE dictations (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("""CREATE TABLE delivery_state (id TEXT PRIMARY KEY REFERENCES dictations(id) ON DELETE CASCADE,
                      operation TEXT, digest TEXT, layout INTEGER NOT NULL, sent INTEGER NOT NULL, uncertain INTEGER NOT NULL)""")
        db.execute("INSERT INTO dictations VALUES (?,?)", (payload["id"], json.dumps(payload)))
        db.execute("INSERT INTO delivery_state VALUES (?,NULL,NULL,1,0,0)", (payload["id"],))
    for _ in range(2):
        with TestClient(vtc.app) as c:
            assert vtc._db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
            assert c.get("/vtc/clipboard/pending").json()["items"][0]["id"] == payload["id"]
            assert c.post("/vtc/abcdef123456/resend").status_code == 409
            assert not vtc.NOTES_FILE.exists()


def test_journal_failed_confirmation_stays_uncertain(live, upstream, monkeypatch):
    def fail(_):
        raise OSError("fsync failed")

    monkeypatch.setattr(vtc.os, "fsync", fail)
    did = post_audio(live, path="/vtc?to=journal").json()["id"]
    settle(live)
    assert live.post(f"/vtc/{did}/resend").status_code == 409

    def before_open(*args):
        raise OSError("permission denied")

    monkeypatch.setattr(vtc, "append_note", before_open)
    assert live.post(f"/vtc/{did}/resend?confirm_uncertain=1").status_code == 200
    settle(live)
    live.portal.call(_reopen_state)
    assert live.post(f"/vtc/{did}/resend").status_code == 409
    assert vtc.NOTES_FILE.read_text(encoding="utf-8").count("готовый текст") == 1
