"""Voice → Whisper → LLM редактор → файл/Telegram/clipboard.

Сервис распознавания, редактирования и доставки диктовок.
Слушает HTTP, принимает голосовой файл (raw body или multipart `file`),
прогоняет через Whisper (STT) → LLM-редактор (оба — через шлюз) и доставляет результат:
  • append в файл-журнал (NextCloud user folder),
  • сообщение в Telegram,
  • POST на Windows Clipboard API.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
# Форма отдаёт базовый тип Starlette: fastapi.UploadFile — его подкласс, и проверка
# по нему отвергала любой файл из multipart.
from starlette.datastructures import UploadFile


# ---------------------------------------------------------------------------
# Config from env
# ---------------------------------------------------------------------------

# URL службы распознавания речи.
WHISPER_URL = os.environ.get(
    "WHISPER_URL", "http://127.0.0.1:4000/speech/lite/transcriptions")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "gigaam-v3")

# URL и модель редактора.
LLM_URL = os.environ.get("LLM_URL", "http://127.0.0.1:4000/v1/chat/completions")
LLM_MODEL = os.environ.get("LLM_MODEL", "chat")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
# Ключ шлюза один на обе услуги: роль `chat` и сквозной маршрут распознавания
# авторизуются им же. Отдельная переменная оставлена на случай, когда служба
# речи снова окажется вне шлюза, — тогда сюда кладётся её собственный токен.
WHISPER_API_KEY = os.environ.get("WHISPER_API_KEY", "") or LLM_API_KEY

PROMPT_PATH = Path(os.environ.get("PROMPT_PATH", "/opt/voice_to_clipboard/prompt.md"))

NOTES_FILE = Path(os.environ.get(
    "NOTES_FILE",
    "/var/lib/voice_to_clipboard/notes.md",
))
# www-data uid/gid on debian — для chown после write (если процесс запущен от www-data, no-op)
NOTES_OWNER_UID = int(os.environ.get("NOTES_OWNER_UID", "33"))
NOTES_OWNER_GID = int(os.environ.get("NOTES_OWNER_GID", "33"))

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

CLIPBOARD_URL = os.environ.get("CLIPBOARD_URL", "http://127.0.0.1:8123/clipboard/")

# Bearer для входящего webhook (опционально). Если пусто — auth выключена.
WEBHOOK_TOKEN = os.environ.get("WEBHOOK_TOKEN", "")

# Bearer для исходящего POST на Windows Clipboard API (опционально). Если задан —
# шлём Authorization: Bearer; Windows-слушатель должен требовать тот же токен.
CLIPBOARD_TOKEN = os.environ.get("CLIPBOARD_TOKEN", "")

# Предел размера входящего аудио — защита от загрузки гигантского тела в память.
MAX_AUDIO_BYTES = int(os.environ.get("MAX_AUDIO_BYTES", str(25 * 1024 * 1024)))  # 25 MiB

# Таймауты
WHISPER_TIMEOUT = float(os.environ.get("WHISPER_TIMEOUT", "120"))
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "120"))
DELIVERY_TIMEOUT = float(os.environ.get("DELIVERY_TIMEOUT", "15"))


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
# httpx/httpcore INFO печатают полные URL включая TG bot token — гасим до WARNING.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("voice2clip")


# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    if not LLM_API_KEY:
        log.warning("LLM_API_KEY не задан — LLM-редактор будет получать 401, доставка сломается")
    if not WEBHOOK_TOKEN:
        log.warning("WEBHOOK_TOKEN не задан — входящий /vtc принимается без аутентификации")
    # Один долгоживущий httpx клиент — переиспользует соединения к шлюзу
    # и api.telegram.org, экономит handshake на каждом запросе.
    async with httpx.AsyncClient() as client:
        app.state.http = client
        yield


app = FastAPI(title="voice-to-clipboard", version="1.0", lifespan=lifespan)

# Сильные ссылки на fire-and-forget задачи доставки: без них event loop держит
# лишь слабую ссылку и GC может убить задачу до завершения (footgun asyncio).
_background_tasks: set[asyncio.Task] = set()


def _fire(coro) -> None:
    task = asyncio.create_task(coro, name=coro.__name__)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    task.add_done_callback(_log_failure)


def _log_failure(task: asyncio.Task) -> None:
    # Сетевая ошибка доставки (work выключен, Telegram недоступен) иначе видна
    # только как «Task exception was never retrieved» без имени доставки.
    if not task.cancelled() and (exc := task.exception()):
        log.warning("%s: %r", task.get_name(), exc)


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def check_token(authorization: Annotated[str | None, Header()] = None) -> None:
    if not WEBHOOK_TOKEN:
        return
    expected = f"Bearer {WEBHOOK_TOKEN}"
    # Сравнение за постоянное время; байты — compare_digest не принимает строки с не-ASCII.
    if not hmac.compare_digest((authorization or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="bad bearer token")


async def read_audio(request: Request) -> tuple[bytes, str]:
    """Читает аудио из запроса. Поддерживает:
    - multipart/form-data с полем `file` или `data`
    - raw body (Content-Type: audio/*)
    """
    ctype = request.headers.get("content-type", "")
    clen = request.headers.get("content-length", "")

    def reject(status: int, detail: str, extra: str = "") -> HTTPException:
        # В журнал — чем был запрос: по одной строке «400 Bad Request» не понять, что
        # прислал клиент (Shortcuts на iOS слал пустое тело, 2026-10-06).
        log.warning("reject %d «%s»: content-type=%r content-length=%r ua=%r%s",
                    status, detail, ctype, clen, request.headers.get("user-agent", ""), extra)
        return HTTPException(status, detail)

    if clen.isdigit() and int(clen) > MAX_AUDIO_BYTES:
        raise reject(413, f"аудио превышает лимит {MAX_AUDIO_BYTES} байт")
    # Тело читается потоком с накопительным пределом: без Content-Length (chunked)
    # проверка выше не срабатывает, а request.body() держал бы в памяти всё присланное.
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_AUDIO_BYTES:
            raise reject(413, f"аудио превышает лимит {MAX_AUDIO_BYTES} байт")
    body = bytes(data)
    if ctype.startswith("multipart/"):
        # Поток запроса уже прочитан — форма разбирается из сохранённого тела.
        async def replay() -> dict:
            return {"type": "http.request", "body": body, "more_body": False}

        # Контекст закрывает временные файлы формы после чтения.
        async with Request(request.scope, replay).form() as form:
            upload = form.get("file") or form.get("data")
            if not isinstance(upload, UploadFile):
                raise reject(400, "multipart: ожидается поле 'file' или 'data'",
                             f" поля={list(form.keys())!r}")
            body = await upload.read()
            mime = upload.content_type or "audio/mp4"
    else:
        mime = ctype or "audio/mp4"
    if not body:
        raise reject(400, "пустое тело запроса")
    return body, mime


async def transcribe(audio: bytes, mime: str, client: httpx.AsyncClient) -> str:
    ext = {"audio/mp4": "m4a", "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/wav": "wav"}.get(mime, "m4a")
    files = {"file": (f"voice.{ext}", audio, mime)}
    data = {"model": WHISPER_MODEL}
    # Заголовок ставится только при наличии ключа.
    headers = {"Authorization": f"Bearer {WHISPER_API_KEY}"} if WHISPER_API_KEY else {}
    r = await client.post(WHISPER_URL, files=files, data=data,
                          headers=headers, timeout=WHISPER_TIMEOUT)
    r.raise_for_status()
    return r.json()["text"].strip()


async def edit_text(raw: str, prompt: str, client: httpx.AsyncClient) -> str:
    r = await client.post(
        LLM_URL,
        headers={"Authorization": f"Bearer {LLM_API_KEY}"},
        json={
            "model": LLM_MODEL,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": raw},
            ],
        },
        timeout=LLM_TIMEOUT,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


def append_note(text: str) -> None:
    NOTES_FILE.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y.%m.%d %H:%M:%S")
    block = f"{stamp}\n{text}\n\n"
    with NOTES_FILE.open("a", encoding="utf-8") as f:
        f.write(block)
    try:
        os.chown(NOTES_FILE, NOTES_OWNER_UID, NOTES_OWNER_GID)
    except PermissionError:
        pass


async def send_telegram(text: str, client: httpx.AsyncClient) -> None:
    if not TG_BOT_TOKEN:
        log.info("telegram: skip (TG_BOT_TOKEN not set)")
        return
    r = await client.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT_ID, "text": text},
        timeout=DELIVERY_TIMEOUT,
    )
    if not r.is_success:
        log.warning("telegram: %s %s", r.status_code, r.text[:200])


async def send_clipboard(text: str, client: httpx.AsyncClient) -> None:
    headers = {"Authorization": f"Bearer {CLIPBOARD_TOKEN}"} if CLIPBOARD_TOKEN else {}
    r = await client.post(
        CLIPBOARD_URL, json={"message": text}, headers=headers, timeout=DELIVERY_TIMEOUT
    )
    if not r.is_success:
        log.warning("clipboard: %s %s", r.status_code, r.text[:200])


@app.get("/vtc/health")
async def health() -> dict:
    return {"ok": True, "prompt_chars": len(await asyncio.to_thread(load_prompt))}


@app.post("/vtc")
async def process(
    request: Request,
    _auth: None = Depends(check_token),
) -> JSONResponse:
    audio, mime = await read_audio(request)
    log.info("recv audio=%d bytes mime=%s", len(audio), mime)

    client: httpx.AsyncClient = request.app.state.http
    raw = await transcribe(audio, mime, client)
    log.info("whisper: %d chars", len(raw))
    edited = await edit_text(raw, await asyncio.to_thread(load_prompt), client)
    log.info("llm: %d chars", len(edited))

    # Файловый ввод-вывод — в потоке: запись журнала и chown не держат event loop.
    await asyncio.to_thread(append_note, edited)
    # Доставку (TG + clipboard) отпускаем fire-and-forget: клиент не ждёт сетевых вызовов.
    _fire(send_telegram(edited, client))
    _fire(send_clipboard(edited, client))

    return JSONResponse({"ok": True, "text": edited})
