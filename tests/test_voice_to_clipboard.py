"""Сервис /vtc: приём аудио, стадии распознавания и редактуры, доставки, карточки.

Две подмены. `client` заменяет стадии и доставки целиком — проверяется приём запроса.
`live` оставляет настоящие функции, а сеть (шлюз, Telegram, слушатель буфера) отдаёт
httpx.MockTransport; журнал пишется во временный каталог.
"""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

import voice_to_clipboard as vtc


@pytest.fixture(autouse=True)
def config(monkeypatch, tmp_path):
    for mode in vtc.MODES:
        name = "prompt.md" if mode == "proof" else f"prompt-{mode}.md"
        (tmp_path / name).write_text(f"промпт {mode}", encoding="utf-8")
    monkeypatch.setattr(vtc, "PROMPT_PATH", tmp_path / "prompt.md")
    monkeypatch.setattr(vtc, "DICTIONARY_PATH", tmp_path / "dictionary.md")
    monkeypatch.setattr(vtc, "NOTES_FILE", tmp_path / "notes" / "journal.md")
    # На Windows os.chown нет, а журнал на debian после записи отдаётся www-data.
    monkeypatch.setattr(vtc.os, "chown", lambda *_args: None, raising=False)
    monkeypatch.setattr(vtc, "WEBHOOK_TOKEN", "")
    monkeypatch.setattr(vtc, "WEBHOOK_AUTH", "off")
    monkeypatch.setattr(vtc, "CLIPBOARD_TOKEN", "")
    monkeypatch.setattr(vtc, "CLIPBOARD_AUTH", "off")
    monkeypatch.setattr(vtc, "TG_BOT_TOKEN", "tg")
    monkeypatch.setattr(vtc, "TG_CHAT_ID", "12345")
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

    async def edit_text(_raw, _prompt, _client):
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
    assert r.json() == {"ok": True, "prompt_chars": {m: len(f"промпт {m}") for m in vtc.MODES}}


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


# Находка 2026-10-26: chown на ФС без смены владельца (EOPNOTSUPP) после успешной записи
# помечал журнал failed.
def test_journal_chown_unsupported_is_not_failure(monkeypatch):
    def unsupported(*_args):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(vtc.os, "chown", unsupported, raising=False)
    vtc.append_note("текст", vtc.datetime(2026, 10, 26, 9, 0))
    assert vtc.NOTES_FILE.read_text(encoding="utf-8") == "2026.10.26 09:00:00\nтекст\n\n"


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
        return httpx.Response(200, json={"applied": True})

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
    (httpx.Response(200, text="OK"), "ok"),  # слушатель до 2026-10-21
    (httpx.Response(503, json={"ok": False, "error": "clipboard busy"}), "failed"),
    (httpx.Response(401, text="unauthorized"), "failed"),
], ids=["stale", "old-listener", "busy", "unauthorized"])
def test_clipboard_reply_status(live, upstream, reply, status):
    upstream.clip = lambda req: reply
    did = post_audio(live).json()["id"]
    settle(live)
    assert vtc._history[did].delivery["clipboard"].split(":")[0] == status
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
    assert vtc.split_message("один два три", 8) == ["один два", "три"]
    assert vtc.split_message("коротко", 10) == ["коротко"]
    assert vtc.split_message("😀😀", 1) == ["😀", "😀"]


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
    assert system == f"промпт proof\n\n{vtc.DICTIONARY_INTRO}\nКовальчук — фамилия\nQwen — модель"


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
    monkeypatch.setattr(vtc, "HISTORY_TTL", 0)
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
        return httpx.Response(200, json={"ok": True})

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
        return httpx.Response(200, json={"ok": True})

    upstream.clip = clipboard
    try:
        first = live.post(f"/vtc/{did}/redo?to=clipboard")
        other = live.post(f"/vtc/{did}/redo?{options}")
        assert other.status_code == 200 and other.json()["id"] != first.json()["id"]
    finally:
        live.portal.call(release.set)
    settle(live)
    assert upstream.count("clip") == 2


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
