# voice_to_clipboard

Диктовка с телефона: аудио распознаётся (GigaAM v3), текст правит LLM-редактор, а результат
попадает в буфер обмена на компьютере Windows (с всплывающим уведомлением), в Telegram и в журнал
в NextCloud.

## Из чего состоит

| Часть | Где работает | Что делает |
|---|---|---|
| `debian/` | debian voice.example.test | FastAPI-сервис: приём аудио `POST /vtc`, распознавание, LLM, рассылка; `GET /vtc/health` |
| `Voice_to_Clipboard.ps1` | Windows clipboard.example.test | приёмник `:8123/clipboard/` → буфер обмена и toast; забирает диктовки, не дошедшие, пока Windows был выключен; `-Restore` — выбор одной из последних обратно в буфер |
| `Voice_to_Clipboard_task.ps1` | Windows | ставит задачу `Voice_to_Clipboard` при входе пользователя и ярлык «Вернуть диктовку» в меню «Пуск» |

В `debian/`: `voice_to_clipboard.py` (сервис), `prompt.md` (промпт редактора),
`voice-to-clipboard.service` (systemd), `voice-to-clipboard.env.example` (образец настроек),
`requirements.txt`, `README.md` (первичная установка). Тесты — `tests/`.

Клиенты — Automate на Android и ярлык Shortcuts на iOS: шлют аудио на `https://voice.example.test/vtc` с
заголовком `Authorization: Bearer <WEBHOOK_TOKEN>`. Копии клиентов с токеном в этот репозиторий
не кладутся.

## Тесты

```bash
.venv/Scripts/python -m pytest -q             # быстрый набор
.venv/Scripts/python -m pytest <путь> -q      # точечно
powershell -NoProfile -Command "Invoke-Pester -Path tests"
```

pytest проверяет сервис (приём, распознавание и редактуру, доставки, карточки) с подменённой сетью,
Pester — слушатель буфера обмена и установщик задачи. Живые проверки через шлюз и приёмка цепочки — `tests/test_live.py`.
Окружение — `.venv` на Python 3.13, как на проде; собирается `venv` + `pip`, а не uv (порядок —
[CLAUDE.md](CLAUDE.md), раздел «Тесты»):

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt
```

## Деплой

- debian: первичная установка, обновление и откат — [debian/README.md](debian/README.md); затем
  сверить боевые файлы с git.
- work: от администратора запустить `Voice_to_Clipboard_task.ps1` из каталога, где рядом лежит
  `Voice_to_Clipboard.ps1`, и перезапустить задачу. Установщик кладёт слушатель в профиль пользователя,
  выдаёт его SID URLACL только на `http://+:8123/clipboard/` и ставит задачу с `RunLevel Limited`.
  При обновлении прежней задачи с `Highest` установщик нужно запустить повторно.
  Слушатель должен жить в сессии пользователя, а не в session 0, и требует переменную
  `CLIPBOARD_TOKEN` пользователя — тот же токен, что у сервиса на debian.

Параметры диктовки (`mode`, `to`, `Idempotency-Key`), карточки `GET /vtc/<id>`, повтор без аудио и
статистика — раздел «API для клиентов» в [debian/README.md](debian/README.md).
Карточки и очередь сохраняются в SQLite на локальном диске debian. Страница `/vtc/review`
позволяет проверить и исправить текст перед отправкой; действие досылки продолжает только
неудавшиеся назначения и неподтверждённые части Telegram. Доступ — по `WEBHOOK_TOKEN`.

## Где работает

- debian voice.example.test: `/opt/voice_to_clipboard/`, служба `voice-to-clipboard.service`, порт
  43171, снаружи — `https://voice.example.test/vtc` (Apache `ProxyPass`). Секреты —
  `/etc/voice_to_clipboard/voice_to_clipboard.env`.
- Windows clipboard.example.test: `%UserProfile%\Voice_to_Clipboard.ps1`, порт 8123.
- Распознавание и LLM — через шлюз LiteLLM на шлюз (маршрут `/speech/lite/transcriptions` и роль
  `chat`, ключ `ключ API шлюза`).

## Документы

- [CLAUDE.md](CLAUDE.md) — части, деплой, внешние зависимости, правила; [AGENTS.md](AGENTS.md) — памятка.
