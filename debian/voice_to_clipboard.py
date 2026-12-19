"""Voice → распознавание → LLM редактор → файл/Telegram/clipboard.

Сервис распознавания, редактирования и доставки диктовок.
Слушает HTTP, принимает голосовой файл (raw body или multipart `file`),
прогоняет через распознавание (STT) → LLM-редактор (оба — через шлюз) и доставляет результат:
  • append в файл-журнал (NextCloud user folder),
  • сообщение в Telegram,
  • POST на Windows Clipboard API.
Назначения независимы: сбой одного не останавливает остальные. Карточка каждой
диктовки (сырой текст, итог, длительности стадий, статусы доставки) хранится на
локальном диске HISTORY_TTL секунд; аудио не хранится.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import sys
import time
import uuid
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError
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

# Промпт режима по умолчанию (корректура); у остальных режимов — prompt-<режим>.md рядом.
PROMPT_PATH = Path(os.environ.get("PROMPT_PATH", "/opt/voice_to_clipboard/prompt.md"))
# Личный словарь имён и терминов — приватный файл вне git; нет файла — нет словаря.
DICTIONARY_PATH = Path(os.environ.get("DICTIONARY_PATH", "/etc/voice_to_clipboard/dictionary.md"))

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

# Bearer для входящего webhook. Пустой токен — ошибка настройки (служба не стартует):
# /vtc опубликован в интернет. Без auth — только явным WEBHOOK_AUTH=off.
WEBHOOK_TOKEN = os.environ.get("WEBHOOK_TOKEN", "")
WEBHOOK_AUTH = os.environ.get("WEBHOOK_AUTH", "on")

# Bearer для исходящего POST на Windows Clipboard API; слушатель на work требует тот же
# токен. Без токена — так же только явным CLIPBOARD_AUTH=off.
CLIPBOARD_TOKEN = os.environ.get("CLIPBOARD_TOKEN", "")
CLIPBOARD_AUTH = os.environ.get("CLIPBOARD_AUTH", "on")

# Предел размера входящего аудио — защита от загрузки гигантского тела в память.
MAX_AUDIO_BYTES = int(os.environ.get("MAX_AUDIO_BYTES", str(25 * 1024 * 1024)))  # 25 MiB
MAX_REVISION_BYTES = 4 * 1024 * 1024
MAX_CLIPBOARD_BYTES = 1024 * 1024  # Read-Body в Voice_to_Clipboard.ps1

# Таймауты
WHISPER_TIMEOUT = float(os.environ.get("WHISPER_TIMEOUT", "120"))
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "120"))
DELIVERY_TIMEOUT = float(os.environ.get("DELIVERY_TIMEOUT", "15"))
# Сколько при остановке службы ждать незавершённые доставки (systemd ждёт 90 с).
SHUTDOWN_GRACE = float(os.environ.get("SHUTDOWN_GRACE", "30"))

# Карточки на локальном диске: срок и число завершённых записей.
STATE_PATH = Path(os.environ.get("STATE_PATH", "/var/lib/voice_to_clipboard/state.sqlite3"))
HISTORY_TTL = float(os.environ.get("HISTORY_TTL", str(24 * 3600)))
HISTORY_MAX = int(os.environ.get("HISTORY_MAX", "100"))
# Активные и недоставленные записи не вытесняются историей. При заполнении — 503.
STATE_MAX = int(os.environ.get("STATE_MAX", "1000"))
# Сколько слушатель на work может забрать диктовку, не дошедшую до буфера (work был выключен,
# пользователь не вошёл): GET /vtc/clipboard/pending.
PENDING_TTL = float(os.environ.get("PENDING_TTL", str(12 * 3600)))
STATE_SWEEP_INTERVAL = 30.0

# Повторы доставки: паузы между тремя попытками; Retry-After длиннее предела не ждём.
RETRY_PAUSES = (2.0, 5.0)
RETRY_AFTER_MAX = 30.0

# Режимы редактора и назначения: клиент выбирает из этих списков, но не модель и не промпт.
MODES = ("proof", "verbatim", "message", "code")
TARGETS = ("clipboard", "telegram", "journal")

# Telegram считает длину сообщения в кодовых единицах UTF-16.
TG_LIMIT = 4096

DICTIONARY_INTRO = (
    "Словарь пользователя — так пишутся имена, организации и термины, которые он диктует. "
    "Бери написание из словаря, только когда распознанное слово явно соответствует записи; "
    "не подставляй слова из словаря по догадке."
)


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

@dataclass(eq=False)
class Dictation:
    id: str
    seq: int  # микросекунды приёма: порядок диктовок, а не окончания их обработки
    received: datetime
    mode: str
    targets: tuple[str, ...]
    audio_sha256: str = ""
    key: str | None = None  # Idempotency-Key клиента
    source: str | None = None  # исходная карточка версии
    redo_edit: bool = False  # повтор с редактурой — отдельная операция от простой пересылки
    operation: str | None = None
    operation_digest: str | None = None
    raw: str | None = None
    text: str | None = None
    error: dict | None = None
    timings: dict[str, float] = field(default_factory=dict)
    delivery: dict[str, str] = field(default_factory=dict)
    delivery_text: str | None = None
    telegram_sent: int = 0
    telegram_uncertain: bool = False
    telegram_layout: int = 0  # Старые карточки возобновляют отправку с исходными границами.
    resending: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    delivery_done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    def card(self) -> dict:
        return {
            "id": self.id, "seq": self.seq, "received": self.received.isoformat(timespec="seconds"),
            "mode": self.mode, "to": list(self.targets), "source": self.source,
            "raw": self.raw, "text": self.text, "error": self.error,
            "timings": self.timings, "delivery": self.delivery,
            "delivery_text": self.delivery_text,
            "resend": {"targets": list(_resend_targets(self)), "uncertain": _resend_uncertain(self)},
            "telegram": {"sent": self.telegram_sent, "uncertain": self.telegram_uncertain},
        }


class StageError(Exception):
    """Сбой стадии обработки: код ответа клиенту и описание без адресов и секретов."""

    def __init__(self, stage: str, status: int, detail: str):
        super().__init__(f"{stage}: {detail}")
        self.stage, self.status, self.detail = stage, status, detail


class DeliveryError(Exception):
    pass


_history: OrderedDict[str, Dictation] = OrderedDict()
_db: sqlite3.Connection | None = None
_state_lock: asyncio.Lock
_submission_lock: asyncio.Lock
_last_seq = 0
_deleted: set[str] = set()
_stats: dict = {}


def _payload(d: Dictation, done: bool | None = None, bound_key: str | None = None) -> str:
    data = {k: v for k, v in vars(d).items() if k not in (
        "done", "delivery_done", "resending", "operation", "operation_digest", "telegram_layout")}
    data.update(received=d.received.isoformat(), done=d.done.is_set() if done is None else done,
                delivery_done=d.delivery_done.is_set())
    if bound_key is not None:
        data["key"] = bound_key
    return json.dumps(data, ensure_ascii=False)


def _write_state(did: str | None, payload: str | None, deleted: set[str],
                 metadata: tuple | None = None) -> None:
    with _db:
        _db.executemany("DELETE FROM dictations WHERE id = ?", [(did,) for did in deleted])
        if did is not None:
            _db.execute("INSERT INTO dictations VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                        (did, payload))
        if metadata is not None:
            seq, operation, digest, layout, sent, uncertain = metadata
            _db.execute("UPDATE sequence SET last=? WHERE last < ?", (seq, seq))
            # Telegram progress is committed independently of the card by _write_telegram_progress.
            _db.execute("INSERT INTO delivery_state VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                        (did, operation, digest, layout, sent, uncertain))


async def _persist(d: Dictation | None = None, *, done: bool | None = None,
                   bound_key: str | None = None) -> None:
    if _db is None:
        return
    async with _state_lock:
        deleted = set(_deleted)
        if d is not None and d.id not in _history:
            if bound_key is not None:
                raise sqlite3.OperationalError("card expired before retry key was saved")
            d = None  # Не вставлять обратно карточку, которую параллельно удалил _prune.
        if d is None and not deleted:
            return
        metadata = (d.seq, d.operation, d.operation_digest, d.telegram_layout,
                    d.telegram_sent, d.telegram_uncertain) if d else None
        payload = _payload(d, done, bound_key) if d else None

        async def commit() -> None:
            await asyncio.to_thread(_write_state, d.id if d else None, payload, deleted, metadata)
            _deleted.difference_update(deleted)
            if bound_key is not None:
                d.key = bound_key

        write = asyncio.create_task(commit())
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # Не закрывать соединение и не пускать следующую транзакцию, пока поток пишет.
            await write
            raise


def _write_telegram_progress(did: str, sent: int, uncertain: bool) -> None:
    with _db:
        updated = _db.execute("UPDATE delivery_state SET sent=?, uncertain=? WHERE id=?", (sent, uncertain, did))
        if updated.rowcount != 1:
            raise sqlite3.OperationalError("Telegram progress has no committed delivery plan")


async def _persist_telegram(d: Dictation, sent: int, uncertain: bool) -> None:
    async def commit() -> None:
        if _db is not None:
            await asyncio.to_thread(_write_telegram_progress, d.id, sent, uncertain)
        d.telegram_sent, d.telegram_uncertain = sent, uncertain

    async with _state_lock:
        write = asyncio.create_task(commit())
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            raise


def _validate_record(d: Dictation, did: str, done: bool, delivery_done: bool) -> None:
    if d.id != did or type(d.seq) is not int or not 0 <= d.seq < 2**63 - 1 or d.mode not in MODES:
        raise ValueError("invalid dictation identity, sequence or mode")
    if type(done) is not bool or type(delivery_done) is not bool or not set(d.targets) <= set(TARGETS):
        raise ValueError("invalid dictation state or targets")
    for value in (d.raw, d.text, d.delivery_text, d.source, d.key, d.operation_digest):
        if value is not None:
            if not isinstance(value, str):
                raise ValueError("invalid dictation text or link")
            value.encode("utf-8")
    d.received.timestamp()  # Проверка диапазона системных часов для старых дат без зоны.
    if d.operation not in (None, "redo", "revise") or not isinstance(d.audio_sha256, str):
        raise ValueError("invalid dictation operation")
    if not isinstance(d.delivery, dict) or any(t not in TARGETS or not isinstance(v, str)
                                               for t, v in d.delivery.items()):
        raise ValueError("invalid delivery state")
    if d.error is not None and (not isinstance(d.error, dict) or
            not isinstance(d.error.get("stage"), str) or not isinstance(d.error.get("detail"), str) or
            type(d.error.get("status")) is not int or not 400 <= d.error["status"] < 600):
        raise ValueError("invalid error state")
    if (type(d.telegram_sent) is not int or d.telegram_sent < 0 or
            type(d.telegram_uncertain) is not bool or d.telegram_layout not in (0, 1)):
        raise ValueError("invalid Telegram progress")


def _open_state() -> None:
    global _db, _last_seq
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _db = sqlite3.connect(STATE_PATH, timeout=5, check_same_thread=False)
    try:
        os.chmod(STATE_PATH, 0o600)
        _db.execute("PRAGMA foreign_keys = ON")
        _db.executescript("""
            BEGIN;
            CREATE TABLE IF NOT EXISTS dictations (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sequence (last INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS delivery_state (
                id TEXT PRIMARY KEY REFERENCES dictations(id) ON DELETE CASCADE,
                operation TEXT, digest TEXT, layout INTEGER NOT NULL,
                sent INTEGER NOT NULL, uncertain INTEGER NOT NULL);
            INSERT INTO sequence SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM sequence);
            COMMIT;
        """)
        _last_seq = _db.execute("SELECT last FROM sequence").fetchone()[0]
        _history.clear()
        _deleted.clear()
        rows = _db.execute("""SELECT d.id, d.data, s.operation, s.digest, s.layout, s.sent, s.uncertain
                              FROM dictations d LEFT JOIN delivery_state s ON d.id = s.id ORDER BY d.rowid""")
        recovered = []
        for did, payload, operation, digest, layout, sent, uncertain in rows:
            try:
                data = json.loads(payload)
                done, delivery_done = data.pop("done"), data.pop("delivery_done")
                data["received"] = datetime.fromisoformat(data["received"])
                if not isinstance(data["targets"], list):
                    raise ValueError("invalid targets")
                data["targets"] = tuple(data["targets"])
                d = Dictation(**data)
                if layout is not None:
                    if uncertain not in (0, 1):
                        raise ValueError("invalid Telegram uncertainty")
                    d.operation, d.operation_digest = operation, digest
                    d.telegram_layout, d.telegram_sent, d.telegram_uncertain = layout, sent, bool(uncertain)
                _validate_record(d, did, done, delivery_done)
                _last_seq = max(_last_seq, d.seq)
                if not done:
                    d.error = {"stage": "interrupted", "status": 503,
                               "detail": "обработка прервана перезапуском; повторите то же аудио"}
                pending = [t for t, status in d.delivery.items() if status == "pending"]
                for target in pending:
                    d.delivery[target] = "uncertain: перезапуск во время доставки"
                if not done or not delivery_done or pending:
                    recovered.append(d)
            except (TypeError, ValueError, KeyError, AttributeError, OSError, OverflowError) as e:
                # Не удалять и не перезаписывать: запись остаётся для восстановления
                # совместимой версией. Содержимое диктовки не попадает в журнал ошибок.
                log.error("state %s: incompatible record (%s); kept in database", did, type(e).__name__)
                continue
            d.done.set()
            d.delivery_done.set()
            _history[d.id] = d
        ordered = sorted(_history.values(), key=lambda d: d.seq)
        _history.clear()
        _history.update((d.id, d) for d in ordered)
        _prune()
        for d in recovered:
            if d.id not in _history:
                continue
            _write_state(d.id, _payload(d), _deleted)
            _deleted.clear()
        _write_state(None, None, _deleted)
        _deleted.clear()
        with _db:
            # Предыдущий релиз мог удалить карточку без каскада в вспомогательную таблицу.
            _db.execute("DELETE FROM delivery_state WHERE id NOT IN (SELECT id FROM dictations)")
            _db.execute("UPDATE sequence SET last=? WHERE last < ?", (_last_seq, _last_seq))
    except BaseException:
        _db.close()
        _db = None
        raise


def _close_state() -> None:
    global _db
    if _db is not None:
        _db.close()
        _db = None


def _reset_stats() -> None:
    _stats.update(since=datetime.now().isoformat(timespec="seconds"), dictations=0,
                  errors=Counter(), stages={}, delivery={t: Counter() for t in TARGETS})


_reset_stats()


def config_problems() -> list[str]:
    problems = []
    if not WEBHOOK_TOKEN and WEBHOOK_AUTH != "off":
        problems.append("WEBHOOK_TOKEN пуст — /vtc был бы открыт всем; без auth — только WEBHOOK_AUTH=off")
    if not CLIPBOARD_TOKEN and CLIPBOARD_AUTH != "off":
        problems.append("CLIPBOARD_TOKEN пуст; буфер обмена без auth — только CLIPBOARD_AUTH=off")
    return problems


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _state_lock, _submission_lock
    if problems := config_problems():
        raise RuntimeError("; ".join(problems))
    if not LLM_API_KEY:
        log.warning("LLM_API_KEY не задан — LLM-редактор будет получать 401, доставка сломается")
    if not WEBHOOK_TOKEN:
        log.warning("WEBHOOK_AUTH=off — входящий /vtc принимается без аутентификации")
    if not CLIPBOARD_TOKEN:
        log.warning("CLIPBOARD_AUTH=off — буфер обмена получает текст без Bearer")
    # Один долгоживущий httpx клиент — переиспользует соединения к шлюзу
    # и api.telegram.org, экономит handshake на каждом запросе.
    _state_lock = asyncio.Lock()
    _submission_lock = asyncio.Lock()
    await asyncio.to_thread(_open_state)
    try:
        async with httpx.AsyncClient() as client:
            app.state.http = client
            sweep = asyncio.create_task(_sweep_state())
            try:
                yield
            finally:
                sweep.cancel()
                await asyncio.gather(sweep, return_exceptions=True)
                # Доставки дорабатывают на живом клиенте.
                await _drain()
    finally:
        await asyncio.to_thread(_close_state)


app = FastAPI(title="voice-to-clipboard", version="1.0", lifespan=lifespan)

# Сильные ссылки на fire-and-forget задачи доставки: без них event loop держит
# лишь слабую ссылку и GC может убить задачу до завершения (footgun asyncio).
_background_tasks: set[asyncio.Task] = set()


def _fire(coro, name: str | None = None) -> None:
    task = asyncio.create_task(coro, name=name or coro.__name__)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    task.add_done_callback(_log_failure)


def _log_failure(task: asyncio.Task) -> None:
    # Сетевая ошибка доставки (work выключен, Telegram недоступен) иначе видна
    # только как «Task exception was never retrieved» без имени доставки.
    if not task.cancelled() and (exc := task.exception()):
        log.warning("%s: %r", task.get_name(), exc)


async def _drain() -> None:
    if not _background_tasks:
        return
    _, pending = await asyncio.wait(set(_background_tasks), timeout=SHUTDOWN_GRACE)
    for task in pending:
        log.warning("shutdown: %s не успела за %.0f с — отменена", task.get_name(), SHUTDOWN_GRACE)
        task.cancel()
    if pending:
        await asyncio.wait(pending)


def _remember(d: Dictation) -> None:
    _prune()
    if len(_history) >= STATE_MAX:
        raise HTTPException(503, "хранилище диктовок заполнено; заберите недоставленное или повторите позже")
    _history[d.id] = d


def _prune() -> None:
    now = time.time()
    edge = now - HISTORY_TTL
    completed = [d for d in _history.values() if d.done.is_set() and d.delivery_done.is_set()]
    expired = {d.id for d in completed if d.received.timestamp() <= edge}
    ordinary = [d for d in completed if d.id not in expired and not (
        d.text and _undelivered(d) and d.received.timestamp() > now - PENDING_TTL)]
    expired.update(d.id for d in ordinary[:max(0, len(ordinary) - HISTORY_MAX)])
    _deleted.update(expired)
    for did in expired:
        del _history[did]


async def _sweep_state() -> None:
    while True:
        await asyncio.sleep(min(STATE_SWEEP_INTERVAL, max(0.01, HISTORY_TTL)))
        _prune()
        try:
            await _persist()
        except sqlite3.Error as e:
            log.warning("state sweep: %s", type(e).__name__)


def _can_replay(d: Dictation) -> bool:
    return d.error is None or (d.error["stage"] == "llm" and not d.delivery_done.is_set())


def _find_retry(key: str | None, digest: str, mode: str, targets: tuple[str, ...]) -> Dictation | None:
    """Сначала тот же ключ; иначе — те же аудио/режим/назначения, если хотя бы одна
    попытка без ключа. Разные явные ключи означают разные записи. Неудачную обработку
    повтор запускает заново."""
    _prune()
    candidates = [d for d in reversed(_history.values()) if not d.source]
    if key is not None:
        for d in candidates:
            if d.key == key:
                if d.audio_sha256 != digest:
                    raise HTTPException(409, "Idempotency-Key уже использован для другого аудио")
                if _can_replay(d):
                    return d
    for d in candidates:
        if (_can_replay(d) and (key is None or d.key is None) and d.audio_sha256 == digest
                and (d.mode, d.targets) == (mode, targets)):
            return d
    return None


def _count_stage(stage: str, seconds: float) -> None:
    s = _stats["stages"].setdefault(stage, {"count": 0, "total_s": 0.0, "max_s": 0.0})
    s["count"] += 1
    s["total_s"] += seconds
    s["max_s"] = max(s["max_s"], seconds)


def load_prompt(mode: str = "proof") -> str:
    path = PROMPT_PATH if mode == "proof" else PROMPT_PATH.with_name(f"prompt-{mode}.md")
    prompt = path.read_text(encoding="utf-8").strip()
    if not prompt:
        raise ValueError("пустой промпт")
    if DICTIONARY_PATH.is_file():
        # Строки с # — пояснения для того, кто ведёт словарь; модели они не нужны.
        words = "\n".join(line for line in DICTIONARY_PATH.read_text(encoding="utf-8").splitlines()
                          if line.strip() and not line.lstrip().startswith("#"))
        if words:
            prompt += f"\n\n{DICTIONARY_INTRO}\n{words}"
    return prompt


def _require_bearer(authorization: str | None, token: str, auth_flag: str) -> None:
    if not token and auth_flag == "off":
        return
    expected = f"Bearer {token}"
    # Сравнение за постоянное время; байты — compare_digest не принимает строки с не-ASCII.
    if not token or not hmac.compare_digest((authorization or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="bad bearer token")


def check_token(authorization: Annotated[str | None, Header()] = None) -> None:
    _require_bearer(authorization, WEBHOOK_TOKEN, WEBHOOK_AUTH)


def check_clipboard_token(authorization: Annotated[str | None, Header()] = None) -> None:
    # Слушатель на work забирает недоставленное тем же токеном, которым служба стучится к нему.
    _require_bearer(authorization, CLIPBOARD_TOKEN, CLIPBOARD_AUTH)


def parse_options(mode: str, to: str | None, default: tuple[str, ...] = TARGETS) -> tuple[str, ...]:
    """Режим и назначения из запроса. `to` не задан — default (все назначения); `to=` — ни
    одного, текст только в ответе."""
    if mode not in MODES:
        raise HTTPException(400, f"mode: одно из {', '.join(MODES)}")
    if to is None:
        return default
    asked = {t.strip() for t in to.split(",") if t.strip()}
    if unknown := asked - set(TARGETS):
        raise HTTPException(400, f"to: неизвестные назначения {sorted(unknown)}; есть {', '.join(TARGETS)}")
    return tuple(t for t in TARGETS if t in asked)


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
    body = r.json()
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str):
        raise ValueError("в ответе распознавания нет строки text")
    return text.strip()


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
    try:
        choice = r.json()["choices"][0]
        content, finish = choice["message"]["content"], choice.get("finish_reason")
    except (KeyError, IndexError, TypeError) as e:
        raise ValueError(f"ответ редактора не по схеме: {e!r}") from e
    # «length» — модель упёрлась в предел и текст обрезан, «content_filter» — отказ.
    if finish not in ("stop", None):
        raise ValueError(f"редактор не закончил ответ: finish_reason={finish}")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("редактор вернул пустой ответ")
    return content


async def run_stage(d: Dictation, stage: str, coro):
    started = time.monotonic()
    try:
        return await coro
    except httpx.TimeoutException as e:
        raise StageError(stage, 504, "таймаут") from e
    except httpx.HTTPStatusError as e:
        raise StageError(stage, 502, f"HTTP {e.response.status_code}") from e
    except httpx.HTTPError as e:
        raise StageError(stage, 502, "нет связи со шлюзом") from e
    except ValueError as e:  # проверки ответа выше и битый JSON
        raise StageError(stage, 502, str(e)[:200]) from e
    finally:
        d.timings[stage] = round(time.monotonic() - started, 2)
        _count_stage(stage, d.timings[stage])


def append_note(text: str, received: datetime) -> None:
    NOTES_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Метка — время приёма, а не записи: быстрая поздняя диктовка может лечь в журнал
    # раньше медленной ранней, а по меткам виден настоящий порядок.
    block = f"{received:%Y.%m.%d %H:%M:%S}\n{text}\n\n"
    with NOTES_FILE.open("a", encoding="utf-8") as f:
        f.write(block)
    try:
        os.chown(NOTES_FILE, NOTES_OWNER_UID, NOTES_OWNER_GID)
    except OSError:  # владелец — удобство NextCloud; текст уже записан
        pass


def _units(s: str) -> int:
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in s)


def split_message(text: str, limit: int) -> list[str]:
    """Режет по границе символа, по возможности сохраняя абзацы и строки."""
    if limit < 1:
        raise ValueError("UTF-16 limit must be positive")
    parts = []
    start = 0
    while start < len(text):
        end, units = start, 0
        while end < len(text):
            ch = ord(text[end])
            pair = (0xD800 <= ch <= 0xDBFF and end + 1 < len(text)
                    and 0xDC00 <= ord(text[end + 1]) <= 0xDFFF)
            width = 2 if pair or ch > 0xFFFF else 1
            if units + width > limit:
                if end == start:
                    end += 2 if pair else 1
                break
            units += width
            end += 2 if pair else 1
        if end < len(text):
            window = text[start:end]
            # Каждый шаг потребляет хотя бы половину окна. Разделитель остаётся
            # с предыдущим текстом и не образует отдельное сообщение.
            for sep in ("\n\n", "\n", " "):
                at = window.rfind(sep, len(window) // 2)
                if text.startswith(sep, end) and window.strip():
                    break
                if at >= 0 and window[:at].strip():
                    end = start + at + len(sep)
                    break
            if text[end].isspace() and not text[end:end + limit].strip():
                # Для следующего окна целиком из пробелов или переводов строки
                # перенести последний символ, если в текущей части останется текст.
                last = start + len(text[start:end].rstrip()) - 1
                if (last > start and 0xDC00 <= ord(text[last]) <= 0xDFFF
                        and 0xD800 <= ord(text[last - 1]) <= 0xDBFF):
                    last -= 1
                if last - start >= len(window) // 2 and text[start:last].strip():
                    end = last
        parts.append(text[start:end])
        start = end
    return parts


def _split_legacy_message(text: str, limit: int) -> list[str]:
    """Границы прежнего релиза для карточек с уже начатой отправкой."""
    parts = []
    start = 0
    while start < len(text):
        units, end = 0, start
        while end < len(text):
            width = 2 if ord(text[end]) > 0xFFFF else 1
            if units + width > limit:
                break
            units += width
            end += 1
        if end < len(text):
            for sep in ("\n\n", "\n", " "):
                if (at := text.rfind(sep, start, end + 1)) > start:
                    end = at
                    break
        end = max(end, start + 1)
        parts.append(text[start:end])
        start = end
    return parts


def _telegram_parts(text: str, legacy: bool) -> list[str]:
    if legacy:
        return _split_legacy_message(text, TG_LIMIT - 10)
    if _units(text) <= TG_LIMIT:
        return [text]
    return split_message(text, TG_LIMIT - 10)


def _retry_after(r: httpx.Response) -> float | None:
    if (v := r.headers.get("retry-after", "")).isdigit():
        return float(v)
    try:  # Telegram кладёт срок в тело: parameters.retry_after
        return float(r.json()["parameters"]["retry_after"])
    except (ValueError, KeyError, TypeError):
        return None


async def post_retrying(client: httpx.AsyncClient, url: str, *, retry_transport: bool = True,
                        retry_server: bool = True,
                        **kwargs) -> httpx.Response:
    """POST с ограниченными повторами при сбое сети, 429 и 5xx; прочие 4xx (401 в том
    числе) не повторяются."""
    pauses = list(RETRY_PAUSES)
    while True:
        try:
            r = await client.post(url, timeout=DELIVERY_TIMEOUT, **kwargs)
        except httpx.TransportError:
            if not pauses or not retry_transport:
                raise
            pause = pauses.pop(0)
        else:
            if not pauses or (r.status_code != 429 and (r.status_code < 500 or not retry_server)):
                return r
            pause = pauses.pop(0)
            if (wait := _retry_after(r)) is not None:
                if wait > RETRY_AFTER_MAX:
                    return r
                pause = max(pause, wait)
        await asyncio.sleep(pause)


async def send_telegram(text: str, client: httpx.AsyncClient, d: Dictation | None = None) -> str | None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return "skipped: TG_BOT_TOKEN или TG_CHAT_ID не задан"
    # Запас под номер части «(123/123) ». Старые отправки продолжаются с теми же границами.
    parts = await asyncio.to_thread(_telegram_parts, text, d is not None and d.telegram_layout == 0)
    for i, part in enumerate(parts, 1):
        if d is not None and i <= d.telegram_sent:
            continue
        if len(parts) > 1:
            part = f"({i}/{len(parts)}) {part}"
        if d is not None:
            # До отправки: авария между запросом и записью ответа имеет неизвестный исход.
            await _persist_telegram(d, d.telegram_sent, True)
        try:
            r = await post_retrying(
                client, f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
                retry_transport=False, retry_server=False,
                json={"chat_id": TG_CHAT_ID, "text": part},
            )
        except httpx.TransportError as e:
            raise DeliveryError(f"uncertain: часть {i}/{len(parts)}, ответ потерян") from e
        if not r.is_success:
            if d is not None and r.status_code < 500:
                await _persist_telegram(d, d.telegram_sent, False)
            # Следующие части не шлём: порядок важнее полноты.
            raise DeliveryError(f"часть {i}/{len(parts)}: HTTP {r.status_code} {r.text[:150]}")
        try:
            accepted = r.json().get("ok") is True
        except (ValueError, AttributeError):
            accepted = False
        if not accepted:
            raise DeliveryError(f"uncertain: часть {i}/{len(parts)}, нет подтверждения Telegram")
        if d is not None:
            await _persist_telegram(d, i, False)
    return None


def _clipboard_payload(text: str, d: Dictation) -> bytes:
    return json.dumps({"message": text, "seq": d.seq, "id": d.id},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _clipboard_limit() -> str:
    return f"текст с полями доставки превышает лимит буфера {MAX_CLIPBOARD_BYTES} байт"


async def send_clipboard(text: str, d: Dictation, client: httpx.AsyncClient) -> str | None:
    body = _clipboard_payload(text, d)
    if len(body) > MAX_CLIPBOARD_BYTES:
        return f"over_limit: {_clipboard_limit()}"
    headers = {"Content-Type": "application/json"}
    if CLIPBOARD_TOKEN:
        headers["Authorization"] = f"Bearer {CLIPBOARD_TOKEN}"
    # seq — порядок приёма: слушатель не даст поздно доставленной ранней диктовке затереть
    # более свежую и ответит applied=false.
    r = await post_retrying(client, CLIPBOARD_URL, content=body, headers=headers)
    if not r.is_success:
        raise DeliveryError(f"HTTP {r.status_code} {r.text[:150]}")
    media_type = r.headers.get("content-type", "").partition(";")[0].strip().lower()
    if r.status_code == 200 and media_type in ("", "text/plain") and r.content == b"OK":
        return None  # подтверждение старого слушателя
    try:
        reply = r.json() if media_type == "application/json" else None
    except ValueError:
        reply = None
    if isinstance(reply, dict) and reply.get("ok") is True:
        if reply.get("applied") is True:
            return None
        if reply.get("applied") is False and reply.get("reason") == "stale":
            return "stale"
        if reply.get("applied") is False and reply.get("reason") == "history":
            return "stored"
    raise DeliveryError("нет подтверждения слушателя буфера")


async def deliver(d: Dictation, text: str, client: httpx.AsyncClient,
                  targets: tuple[str, ...] | None = None, *, resume: bool = False) -> None:
    """Рассылка по назначениям; итог каждого — в карточке и одной строкой журнала службы."""
    targets = d.targets if targets is None else targets
    senders = {
        "journal": lambda: asyncio.to_thread(append_note, text, d.received),
        "telegram": lambda: send_telegram(text, client, d),
        "clipboard": lambda: send_clipboard(text, d, client),
    }

    async def run(target: str) -> None:
        try:
            d.delivery[target] = await senders[target]() or "ok"
        except asyncio.CancelledError:
            d.delivery[target] = "cancelled"
            raise
        except Exception as e:  # сбой одного назначения не трогает остальные
            d.delivery[target] = f"failed: {e!r}"[:200]
        finally:
            await _persist(d)

    try:
        outcomes = await asyncio.gather(*(run(t) for t in TARGETS if t in targets), return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                log.warning("%s delivery state: %s", d.id, type(outcome).__name__)
    finally:
        d.delivery_done.set()
        d.resending = False
        await _persist(d)
        for target in (targets if resume else TARGETS):
            _stats["delivery"][target][d.delivery[target].split(":")[0]] += 1
        log.info("%s delivery %s", d.id, " ".join(f"{t}={d.delivery[t]}" for t in TARGETS))


async def _prepare_delivery(d: Dictation, text: str, targets: tuple[str, ...], *, resume: bool = False) -> None:
    d.delivery_text = text
    d.delivery_done.clear()
    for target in TARGETS:
        if target in targets:
            d.delivery[target] = "pending"
        elif not resume:
            d.delivery[target] = "skipped"
    if not targets:
        d.delivery_done.set()
    await _persist(d, done=True)


def _internal_error(d: Dictation, error: Exception) -> None:
    if not d.error or d.error["stage"] != "internal":
        _stats["errors"]["internal"] += 1
    d.error = {"stage": "internal", "status": 500, "detail": "внутренняя ошибка"}
    log.error("%s internal: %s", d.id, type(error).__name__)


async def _finish(d: Dictation, client: httpx.AsyncClient, text: str | None = None,
                  targets: tuple[str, ...] = ()) -> None:
    if d.text is None and d.error is None:
        _internal_error(d, RuntimeError("processing interrupted"))
    try:
        if text is None:
            d.delivery_done.set()
            await _persist(d, done=True)
        else:
            # Результат и весь план фиксируются до первого обращения к получателю.
            await _prepare_delivery(d, text, targets)
    except asyncio.CancelledError:
        d.delivery_done.set()
        for target in targets:
            d.delivery[target] = "cancelled"
        raise
    except Exception as e:
        for target in targets:
            d.delivery[target] = "failed: план доставки не сохранён"
        d.delivery_done.set()
        _internal_error(d, e)
    else:
        if targets:
            _fire(deliver(d, text, client, targets), name=f"deliver {d.id}")
        elif text is not None:
            for target in TARGETS:
                _stats["delivery"][target]["skipped"] += 1
    finally:
        d.done.set()


async def _ready_text(d: Dictation, text: str, client: httpx.AsyncClient) -> None:
    d.text = text
    await _finish(d, client, text, d.targets)


async def handle(d: Dictation, client: httpx.AsyncClient, audio: bytes | None = None,
                 mime: str = "") -> None:
    """Распознавание (если пришло аудио), редактура, запуск доставок; итог — в карточке."""
    text = None
    targets = ()
    try:
        await _persist(d)
        if audio is not None:
            d.raw = await run_stage(d, "asr", transcribe(audio, mime, client))
            await _persist(d)
            log.info("%s asr: %d chars за %.1f с", d.id, len(d.raw), d.timings["asr"])
        if not d.raw:
            # Тишина или шум: редактору нечего править, назначения не трогаем.
            raise StageError("asr", 422, "речь не распознана")
        try:
            prompt = await asyncio.to_thread(load_prompt, d.mode)
        except (OSError, UnicodeError, ValueError) as e:  # промпт или словарь не раскатан или испорчен
            raise StageError("prompt", 500, "промпт не прочитан") from e
        edited = await run_stage(d, "llm", edit_text(d.raw, prompt, client))
        d.text = edited if d.mode == "code" else edited.strip()
        log.info("%s llm: %d chars за %.1f с", d.id, len(d.text), d.timings["llm"])
        text, targets = d.text, d.targets
    except StageError as e:
        d.error = {"stage": e.stage, "status": e.status, "detail": e.detail}
        _stats["errors"][e.stage] += 1
        log.error("%s %s: %s (%r)", d.id, e.stage, e.detail, e.__cause__)
        if e.stage == "llm":
            # Распознанное не теряется: в Telegram и журнал — с пометкой, что текст без
            # правки; в буфер — нет, сырая речь не выдаётся за отредактированный текст.
            text = f"⚠️ Редактор не ответил ({e.detail}) — текст без правки, id {d.id}:\n\n{d.raw}"
            targets = tuple(t for t in d.targets if t != "clipboard")
    except Exception as e:
        _internal_error(d, e)
    finally:
        await _finish(d, client, text, targets)


def _reply(d: Dictation) -> JSONResponse:
    if d.error:
        body = {"ok": False, "id": d.id, "stage": d.error["stage"], "error": d.error["detail"]}
        if d.raw:
            body["raw"] = d.raw
        return JSONResponse(body, status_code=d.error["status"])
    return JSONResponse({"ok": True, "id": d.id, "text": d.text, "mode": d.mode, "to": list(d.targets)})


def _binding_error(d: Dictation, error: sqlite3.Error) -> JSONResponse:
    log.error("%s Idempotency-Key: %s", d.id, type(error).__name__)
    return JSONResponse({"ok": False, "id": d.id, "stage": "internal",
                         "error": "не удалось сохранить ключ; повторите запрос"}, status_code=503)


def _new(mode: str, targets: tuple[str, ...], *, clipboard_text: str | None = None, **kw) -> Dictation:
    global _last_seq
    seq = max(_last_seq + 1, time.time_ns() // 1000)
    d = Dictation(uuid.uuid4().hex[:12], seq, datetime.fromtimestamp(time.time()).astimezone(), mode, targets,
                  telegram_layout=1, **kw)
    if clipboard_text is not None and "clipboard" in targets:
        if len(_clipboard_payload(clipboard_text, d)) > MAX_CLIPBOARD_BYTES:
            raise HTTPException(413, _clipboard_limit())
    _remember(d)
    _last_seq = seq
    _stats["dictations"] += 1
    return d


@app.get("/vtc/health")
async def health() -> dict:
    chars = {m: len(await asyncio.to_thread(load_prompt, m)) for m in MODES}
    return {"ok": True, "prompt_chars": chars}


@app.get("/vtc/stats")
async def stats(_auth: None = Depends(check_token)) -> dict:
    _prune()
    await _persist()
    now = time.time()
    queue = _pending_cards(now)
    stages = {s: {"count": v["count"], "avg_s": round(v["total_s"] / v["count"], 2), "max_s": v["max_s"]}
              for s, v in _stats["stages"].items()}
    return {"since": _stats["since"], "dictations": _stats["dictations"], "errors": _stats["errors"],
            "stages": stages, "delivery": _stats["delivery"],
            "storage": {"used": len(_history), "max": STATE_MAX,
                        "fill_ratio": len(_history) / STATE_MAX if STATE_MAX > 0 else None},
            "clipboard_queue": {"size": len(queue), "oldest_age_s": max(
                (_age(d, now) for d in queue), default=None)}}


def _undelivered(d: Dictation) -> bool:
    return d.delivery.get("clipboard", "").startswith(("failed", "cancelled", "uncertain", "over_limit"))


def _age(d: Dictation, now: float) -> int:
    return max(0, round(now - d.received.timestamp()))


def _pending_cards(now: float) -> list[Dictation]:
    edge = now - PENDING_TTL
    return [d for d in _history.values() if d.received.timestamp() > edge and d.text and _undelivered(d)]


def _resend_targets(d: Dictation) -> tuple[str, ...]:
    if not d.done.is_set() or not d.delivery_done.is_set():
        return ()
    return tuple(t for t in d.targets if d.delivery.get(t, "").startswith(("failed", "cancelled", "uncertain")))


def _resend_uncertain(d: Dictation) -> bool:
    targets = _resend_targets(d)
    return ((d.telegram_uncertain and "telegram" in targets) or
            any(d.delivery[t].startswith(("cancelled", "uncertain")) for t in targets))


def _recent_state(d: Dictation) -> str:
    if not d.done.is_set():
        return "processing"
    if not d.delivery_done.is_set():
        return "pending"
    if _resend_uncertain(d):
        return "uncertain"
    if (d.error or _resend_targets(d) or _undelivered(d)
            or any(d.delivery.get(t, "").startswith("skipped") for t in d.targets)):
        return "failed"
    return "delivered" if d.targets else "draft"


@app.get("/vtc/recent")
async def recent(_auth: None = Depends(check_token)) -> JSONResponse:
    _prune()
    await _persist()
    now = time.time()
    items = [{"id": d.id, "source": d.source, "received": d.received.isoformat(timespec="seconds"),
              "mode": d.mode, "state": _recent_state(d),
              "expires_in_s": max(0, round(HISTORY_TTL - (now - d.received.timestamp())))
              if d.done.is_set() and d.delivery_done.is_set() else None}
             for d in reversed(_history.values())]
    return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})


@app.get("/vtc/clipboard/pending")
async def clipboard_pending(_auth: None = Depends(check_clipboard_token)) -> dict:
    """Диктовки, не дошедшие до буфера за PENDING_TTL, по порядку приёма. Отдаются, пока
    слушатель не подтвердит их: ответ может не дойти, слушатель — упасть до записи в историю.
    Класть ли их в буфер, решает слушатель."""
    _prune()
    await _persist()
    now = time.time()
    items = [{"id": d.id, "seq": d.seq, "age_s": _age(d, now), "text": d.text} for d in _pending_cards(now)]
    if items:
        log.info("clipboard pending: слушателю отдано %s", ",".join(i["id"] for i in items))
    return {"items": items}


@app.delete("/vtc/clipboard/pending")
async def clipboard_ack(ids: str, _auth: None = Depends(check_clipboard_token)) -> dict:
    """Подтверждение слушателя: эти диктовки (id через запятую) он записал в историю, и больше
    они не отдаются."""
    acked = []
    for did in ids.split(","):
        if (d := _history.get(did)) and _undelivered(d):
            previous = d.delivery["clipboard"]
            d.delivery["clipboard"] = "handed"
            try:
                await _persist(d)
            except sqlite3.Error:
                d.delivery["clipboard"] = previous
                raise HTTPException(503, "не удалось сохранить подтверждение") from None
            acked.append(did)
    if acked:
        log.info("clipboard pending: слушатель взял %s", ",".join(acked))
    return {"acked": acked}


@app.post("/vtc")
async def process(
    request: Request,
    mode: str = "proof",
    to: str | None = None,
    idempotency_key: Annotated[str | None, Header()] = None,
    _auth: None = Depends(check_token),
) -> JSONResponse:
    targets = parse_options(mode, to)
    started = time.monotonic()
    audio, mime = await read_audio(request)
    digest = hashlib.sha256(audio).hexdigest()
    async with _submission_lock:
        prev = _find_retry(idempotency_key, digest, mode, targets)
        if prev is None:
            d = _new(mode, targets, audio_sha256=digest, key=idempotency_key)
        elif prev.key is None and idempotency_key is not None:
            try:
                await _persist(prev, bound_key=idempotency_key)
            except sqlite3.Error as e:
                return _binding_error(prev, e)
    if prev is not None:
        log.info("%s повтор отправки — ответ прежней обработки", prev.id)
        await prev.done.wait()
        response = _reply(prev)
        response.headers["Idempotency-Replayed"] = "true"
        return response
    d.timings["receive"] = round(time.monotonic() - started, 2)
    _count_stage("receive", d.timings["receive"])
    log.info("%s recv audio=%d bytes mime=%s mode=%s to=%s",
             d.id, len(audio), mime, mode, ",".join(targets) or "-")
    await handle(d, request.app.state.http, audio, mime)
    response = _reply(d)
    response.headers["Idempotency-Replayed"] = "false"
    return response


async def _card(did: str) -> Dictation:
    _prune()
    if (d := _history.get(did)) is None:
        await _persist()
        raise HTTPException(404, "нет такой диктовки (или истёк срок хранения)")
    return d


@app.get("/vtc/review")
@app.get("/vtc/{did}/review")
async def review_page() -> FileResponse:
    # Общая оболочка без личных данных; карточка загружается только с Bearer в заголовке.
    return FileResponse(Path(__file__).with_name("review.html"), headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
                                   "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    })


@app.get("/vtc/review.js")
async def review_script() -> FileResponse:
    return FileResponse(Path(__file__).with_name("review.js"), media_type="text/javascript")


@app.get("/vtc/review.css")
async def review_style() -> FileResponse:
    return FileResponse(Path(__file__).with_name("review.css"), media_type="text/css")


@app.get("/vtc/{did}")
async def card(did: str, _auth: None = Depends(check_token)) -> dict:
    d = await _card(did)
    await _persist()
    return d.card()


def _find_operation(operation: str, key: str | None, digest: str) -> Dictation | None:
    if key is None:
        return None
    _prune()
    for d in reversed(_history.values()):
        if d.operation == operation and d.key == key:
            if d.operation_digest != digest:
                raise HTTPException(409, "Idempotency-Key уже использован для другой версии")
            if not d.done.is_set() or not d.error or d.error["stage"] not in ("interrupted", "internal"):
                return d
    return None


def _operation_digest(*values) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=True).encode()).hexdigest()


@app.post("/vtc/{did}/redo")
async def redo(
    did: str,
    request: Request,
    mode: str | None = None,
    to: str | None = None,
    edit: bool = False,
    _auth: None = Depends(check_token),
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Повтор без аудио: прежний текст — в выбранные назначения; с edit=1 или другим
    режимом — сначала заново через редактор."""
    digest = _operation_digest(did, mode, to, edit) if idempotency_key is not None else None
    if prev := _find_operation("redo", idempotency_key, digest):
        await prev.done.wait()
        return _reply(prev)
    src = await _card(did)
    if not src.done.is_set():
        raise HTTPException(409, "диктовка ещё обрабатывается")
    mode = mode or src.mode
    targets = parse_options(mode, to, src.targets)
    needs_edit = edit or mode != src.mode or not src.text
    if needs_edit and not src.raw:
        raise HTTPException(409, "у диктовки нет распознанного текста")
    # Без await до _new: повтор видит эту же операцию и во время редактуры, и до конца
    # доставки. После доставки пользователь может намеренно переслать текст снова.
    for prev in reversed(_history.values()):
        if (idempotency_key is None and prev.operation == "redo" and prev.key is None and prev.source == src.id
                and (prev.mode, prev.targets, prev.redo_edit) == (mode, targets, needs_edit)
                and not prev.delivery_done.is_set()):
            await prev.done.wait()
            return _reply(prev)
    d = _new(mode, targets, source=src.id, raw=src.raw, redo_edit=needs_edit,
             operation="redo", key=idempotency_key, operation_digest=digest,
             clipboard_text=src.text if not needs_edit else None)
    log.info("%s redo %s mode=%s to=%s edit=%s", d.id, src.id, mode, ",".join(targets) or "-", edit)
    client = request.app.state.http
    if needs_edit:
        await handle(d, client)
    else:
        await _ready_text(d, src.text, client)
    return _reply(d)


class Revision(BaseModel):
    raw: str | None = Field(default=None, max_length=1024 * 1024, strict=True)
    text: str | None = Field(default=None, max_length=1024 * 1024, strict=True)


async def read_revision(request: Request) -> Revision:
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_REVISION_BYTES:
        raise HTTPException(413, "правка превышает лимит тела запроса")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REVISION_BYTES:
            raise HTTPException(413, "правка превышает лимит тела запроса")
    try:
        return Revision.model_validate_json(body)
    except ValidationError as e:
        raise HTTPException(422, "некорректный JSON или поля raw/text") from e


@app.post("/vtc/{did}/revise")
async def revise(did: str, request: Request, to: str = "", _auth: None = Depends(check_token),
                 revision: Revision = Depends(read_revision),
                 idempotency_key: Annotated[str | None, Header()] = None) -> JSONResponse:
    if (revision.raw is None) == (revision.text is None):
        raise HTTPException(400, "задайте ровно одно поле: raw или text")
    value = revision.raw if revision.raw is not None else revision.text
    if not value.strip():
        raise HTTPException(400, "исправленный текст пуст")
    digest = _operation_digest(did, to, revision.raw, revision.text) if idempotency_key is not None else None
    if prev := _find_operation("revise", idempotency_key, digest):
        await prev.done.wait()
        return _reply(prev)
    src = await _card(did)
    if not src.done.is_set():
        raise HTTPException(409, "диктовка ещё обрабатывается")
    targets = parse_options(src.mode, to)
    d = _new(src.mode, targets, source=src.id, operation="revise", key=idempotency_key,
             operation_digest=digest, clipboard_text=revision.text,
             raw=revision.raw if revision.raw is not None else src.raw)
    if revision.raw is not None:
        await handle(d, request.app.state.http)
    else:
        await _ready_text(d, revision.text, request.app.state.http)
    return _reply(d)


@app.post("/vtc/{did}/resend")
async def resend(did: str, request: Request, confirm_uncertain: bool = False,
                 _auth: None = Depends(check_token)) -> dict:
    d = await _card(did)
    if d.resending:
        return d.card()
    if not d.done.is_set() or not d.delivery_done.is_set():
        raise HTTPException(409, "обработка или доставка ещё выполняется")
    targets = _resend_targets(d)
    if not targets:
        return d.card()
    if not d.delivery_text:
        raise HTTPException(409, "нет готового текста доставки")
    if _resend_uncertain(d) and not confirm_uncertain:
        raise HTTPException(409, "исход прошлой доставки неизвестен; возможны дубли, confirm_uncertain=1")
    d.resending = True
    previous = dict(d.delivery)
    try:
        await _prepare_delivery(d, d.delivery_text, targets, resume=True)
    except sqlite3.Error:
        d.resending = False
        d.delivery_done.set()
        d.delivery = previous
        raise HTTPException(503, "не удалось сохранить план доставки") from None
    except asyncio.CancelledError:
        d.resending = False
        d.delivery_done.set()
        d.delivery = previous
        raise
    _fire(deliver(d, d.delivery_text, request.app.state.http, targets, resume=True), name=f"resend {d.id}")
    return d.card()
