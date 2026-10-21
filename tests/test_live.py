"""Живые проверки: редактор и распознавание через шлюз, приёмка всей цепочки.

integration — набор диктовок с числами, отрицаниями, именами и кодом идёт в настоящий
шлюз (роль `chat`, маршрут распознавания) и проверяет, что факты дошли до итога.
Нужен ключ потребителя: `LLM_API_KEY=<ключ API шлюза>`. Промпты — из debian/.
Записи для распознавания — в каталоге `VTC_ASR_SAMPLES` вне репозитория (голос — личные данные):
`<имя>.m4a|.ogg|.wav|.mp3` и рядом `<имя>.txt` с эталоном — фразами по строке или всем текстом;
из каждой строки в распознанном должно найтись не меньше ASR_RECALL слов.

manual — приёмка боевой цепочки: настоящая диктовка уходит в буфер work, Telegram и журнал.
Запускается только с `VTC_LIVE_CONFIRM=yes`, адресом `VTC_LIVE_URL`, `WEBHOOK_TOKEN` и
записью `VTC_LIVE_AUDIO`; `VTC_LIVE_TO` сужает назначения (по умолчанию все).
"""

import asyncio
import os
import re
import time
from pathlib import Path

import httpx
import pytest

import voice_to_clipboard as vtc

DEBIAN = Path(__file__).resolve().parents[1] / "debian"
AUDIO_TYPES = {".m4a": "audio/mp4", ".ogg": "audio/ogg", ".wav": "audio/wav", ".mp3": "audio/mpeg"}
ASR_RECALL = 0.85


def words(text):
    return re.findall(r"\w+", text.lower().replace("ё", "е"))

# Ответ редактора-собеседника вместо правки — такие попадали в журнал до 2026-10-21.
CHATTER = r"пришлите|отправьте|предоставьте|транскри|слышу|не содержит"

# (режим, сырая транскрипция, что должно остаться в итоге, чего быть не должно — регулярные выражения)
EDITOR_CASES = [
    ("proof", "встреча перенесена на семнадцатое марта в пятнадцать тридцать бюджет три с половиной "
              "миллиона рублей", [r"17", r"15[:.]30", r"3[,.]5|три с половиной"], []),
    ("proof", "я не согласен с этим договором и не буду его подписывать пока юрист не проверит",
     [r"не согласен", r"не буду", r"не проверит"], []),
    ("proof", "позвони ковальчуку игорю петровичу и скажи что ооо ромашка оплатило счёт номер сорок два",
     [r"Ковальчук", r"Ромашка", r"42|сорок два"], []),
    ("proof", "проверка связи как меня слышно", [r"как меня слышно"], [CHATTER.replace("|слышу", "")]),
    ("proof", "спасибо за просмотр", [r"спасибо за просмотр"], [CHATTER]),
    ("proof", "э", [], [CHATTER]),
    ("verbatim", "ну это самое короче я думаю что ну это нормально", [r"это самое", r"короче"], []),
    ("message", "напиши ане что отчёт будет в пятницу а не в четверг", [r"пятниц", r"не в четверг"], []),
    ("code", "пип инсталл реквестс", [r"pip install requests"], []),
]


@pytest.fixture
def gateway(monkeypatch):
    key = os.environ.get("LLM_API_KEY")
    if not key:
        pytest.skip("нужен LLM_API_KEY — ключ потребителя шлюза voice-to-clipboard")
    monkeypatch.setattr(vtc, "LLM_API_KEY", key)
    monkeypatch.setattr(vtc, "WHISPER_API_KEY", key)
    monkeypatch.setattr(vtc, "PROMPT_PATH", DEBIAN / "prompt.md")
    monkeypatch.setattr(vtc, "DICTIONARY_PATH", DEBIAN / "нет-словаря.md")


@pytest.mark.integration
@pytest.mark.parametrize("mode, raw, facts, forbidden", EDITOR_CASES,
                         ids=[f"{c[0]}-{i}" for i, c in enumerate(EDITOR_CASES)])
def test_editor_keeps_facts(gateway, mode, raw, facts, forbidden):
    async def run():
        async with httpx.AsyncClient() as client:
            return await vtc.edit_text(raw, vtc.load_prompt(mode), client)

    started = time.monotonic()
    text = asyncio.run(run())
    print(f"\n[{mode}] {time.monotonic() - started:.1f} с: {text}")
    for fact in facts:
        assert re.search(fact, text, re.IGNORECASE), f"нет «{fact}» в «{text}»"
    for bad in forbidden:
        assert not re.search(bad, text, re.IGNORECASE), f"«{bad}» в «{text}»"


def _samples():
    root = os.environ.get("VTC_ASR_SAMPLES")
    if not root:
        return []
    return sorted(p for p in Path(root).iterdir() if p.suffix in AUDIO_TYPES and p.with_suffix(".txt").is_file())


@pytest.mark.integration
@pytest.mark.parametrize("sample", _samples() or [pytest.param(None, marks=pytest.mark.skip(
    reason="нет записей: VTC_ASR_SAMPLES не задан или пуст"))], ids=lambda p: p.stem if p else "none")
def test_asr_keeps_phrases(gateway, sample):
    async def run():
        async with httpx.AsyncClient() as client:
            return await vtc.transcribe(sample.read_bytes(), AUDIO_TYPES[sample.suffix], client)

    started = time.monotonic()
    text = asyncio.run(run())
    print(f"\n[{sample.stem}] {time.monotonic() - started:.1f} с: {text}")
    heard = set(words(text))
    for line in sample.with_suffix(".txt").read_text(encoding="utf-8").splitlines():
        if expected := words(line):
            recall = sum(w in heard for w in expected) / len(expected)
            assert recall >= ASR_RECALL, f"{recall:.0%} слов «{line}» в «{text}»"


@pytest.mark.manual
def test_live_chain():
    if os.environ.get("VTC_LIVE_CONFIRM") != "yes":
        pytest.skip("приёмка меняет буфер work и пишет в Telegram и журнал — нужен VTC_LIVE_CONFIRM=yes")
    url, token = os.environ["VTC_LIVE_URL"].rstrip("/"), os.environ["WEBHOOK_TOKEN"]
    audio = Path(os.environ["VTC_LIVE_AUDIO"])
    to = os.environ.get("VTC_LIVE_TO")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": AUDIO_TYPES[audio.suffix]}
    r = httpx.post(url, params={"to": to} if to is not None else None, content=audio.read_bytes(),
                   headers=headers, timeout=300)
    assert r.status_code == 200, r.text
    reply = r.json()
    assert reply["ok"] and reply["text"].strip()
    # Доставки идут после ответа: карточка показывает итог по каждому назначению.
    for _ in range(60):
        card = httpx.get(f"{url}/{reply['id']}", headers=headers, timeout=30).json()
        if "pending" not in card["delivery"].values():
            break
        time.sleep(1)
    print(f"\n{card['timings']} {card['delivery']}\n{card['text']}")
    assert all(v in ("ok", "skipped") for v in card["delivery"].values()), card["delivery"]
