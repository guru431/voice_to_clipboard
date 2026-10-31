# Voice to Clipboard на Debian

Сервис распознавания, редактирования и доставки диктовок.

## Цепочка

1. Клиент (Automate на Android, Shortcuts на iOS) шлёт `POST` с аудио (raw body) на endpoint сервиса.
2. Сервис → распознавание через шлюз LiteLLM (`gateway.example.test:4000/speech/lite/transcriptions` —
   сквозной маршрут к службе диктовки, GigaAM v3 на процессоре; так обращение попадает в учёт).
   Пустой результат (тишина, шум) — ответ `422`, редактор и назначения не вызываются.
3. Текст → LLM-редактор через тот же шлюз (роль `chat`) с промптом режима ([prompt.md](prompt.md) и `prompt-*.md`).
   Обрезанный (`finish_reason=length`), пустой или не по схеме ответ — ошибка, а не результат.
4. Доставка — после ответа клиенту, по назначениям независимо: сбой одного не останавливает остальные.
   - append в `/var/lib/voice_to_clipboard/notes.md` с меткой времени приёма
   - `sendMessage` в Telegram в настроенный чат; текст длиннее 4096 единиц UTF-16 уходит частями
     `(1/N)`, по порядку,
   - `POST` на Windows Clipboard API (`clipboard.example.test:8123/clipboard/`) с `seq` — микросекундами приёма:
     слушатель не даст поздно доставленной ранней диктовке затереть более свежую (`applied: false`).

   Telegram и буфер повторяются до трёх раз при сбое сети, `429` (с учётом `Retry-After` до 30 с) и `5xx`;
   прочие `4xx` (`401` в том числе) не повторяются. Итог — строкой `<id> delivery clipboard=… telegram=…
   journal=…` в журнале службы и в карточке диктовки. Сбой редактора после распознавания: клиенту —
   `502`/`504` с сырым текстом в поле `raw`, в Telegram и журнал — сырой текст с пометкой «без правки»,
   в буфер — ничего.

## Файлы

- [voice_to_clipboard.py](voice_to_clipboard.py) — FastAPI приложение.
- [prompt.md](prompt.md) — системный промпт редактора (режим `proof`); `prompt-verbatim.md`,
  `prompt-message.md`, `prompt-code.md` — остальных режимов.
- [requirements.txt](requirements.txt) — зависимости.
- [voice-to-clipboard.service](voice-to-clipboard.service) — systemd unit.
- [voice-to-clipboard.env.example](voice-to-clipboard.env.example) — шаблон env-файла.

## Деплой на debian

Скопируйте каталог `debian/` из корня репозитория на сервер. Пример ниже использует Debian с
установленными `python3-venv`, `rsync` и systemd. Выполните команды из корня копии на сервере.

```bash
sudo install -d -m 0755 /opt/voice_to_clipboard
sudo rsync -a debian/ /opt/voice_to_clipboard/
sudo python3 -m venv /opt/voice_to_clipboard/.venv
sudo /opt/voice_to_clipboard/.venv/bin/pip install -r /opt/voice_to_clipboard/requirements.txt
sudo install -d -m 0750 -o root -g www-data /etc/voice_to_clipboard
if ! sudo test -e /etc/voice_to_clipboard/voice_to_clipboard.env; then
  sudo install -m 0640 -o root -g www-data \
    /opt/voice_to_clipboard/voice-to-clipboard.env.example \
    /etc/voice_to_clipboard/voice_to_clipboard.env
fi
sudoedit /etc/voice_to_clipboard/voice_to_clipboard.env
sudo install -m 0644 /opt/voice_to_clipboard/voice-to-clipboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now voice-to-clipboard
```

В файле настроек укажите реальные URL распознавания, редактора и слушателя Windows. Заполните ключ
шлюза, если он нужен, и настройте отдельные случайные токены для webhook и слушателя. Для Telegram
укажите токен бота и ID чата. По умолчанию журнал пишется в каталог состояния службы.
Для журнала во внешнем каталоге задайте `NOTES_FILE` и дайте `www-data` доступ на запись.
Добавьте разрешённый каталог через `ReadWritePaths` в drop-in systemd. Пару `NOTES_OWNER_UID` и
`NOTES_OWNER_GID` задайте для пользователя службы.

Вход для телефона настройте через HTTPS-прокси. Ограничьте прямой доступ к порту FastAPI и к
порту приёмника Windows доверенной сетью. Личный словарь, если он нужен, укажите в `DICTIONARY_PATH`.

## Smoke-test

С debian (или любой LAN-машины, у которой есть `.m4a`):

```bash
curl -X POST http://voice.example.test:43171/vtc \
  -H 'Content-Type: audio/mp4' \
  -H "Authorization: Bearer $WEBHOOK_TOKEN" \
  --data-binary @sample.m4a \
  -i
```

Ожидаемое: `200 OK` + JSON `{"ok": true, "id": "...", "text": "...", "mode": "proof", "to": [...]}`.
Параллельно:

- появляется toast на work-станции (clipboard.example.test) и текст в её буфере обмена,
- сообщение в Telegram в настроенный чат,
- появляется новая запись в настроенном Markdown-журнале.

Итог по каждому назначению — `GET /vtc/<id>` (поле `delivery`). Та же приёмка автоматом — тест
`manual` в `tests/test_live.py` (порядок запуска — в его docstring).

`curl http://voice.example.test:43171/vtc/health` — готовность: промпты всех режимов читаются
(path под ProxyPass `/vtc/...`).

## Где взять секреты

Возьмите ключ для используемого шлюза у его администратора, для Telegram — токен своего бота.
Создайте два разных токена для `WEBHOOK_TOKEN` и `CLIPBOARD_TOKEN`. Введите их в защищённый файл
настроек. Для буфера продублируйте `CLIPBOARD_TOKEN` в окружении пользователя Windows, для
телефона добавьте `WEBHOOK_TOKEN` в заголовок `Authorization: Bearer …`.

## API для клиентов

Клиенты (Automate на Android, ярлык Shortcuts на iOS — см. CLAUDE.md проекта) шлют на:

- из LAN: `http://voice.example.test:43171/vtc`
- через интернет: `https://voice.example.test/vtc` через настроенный HTTPS-прокси.

Тело — raw audio bytes с `Content-Type: audio/mp4` (или multipart с полем `file`/`data`), не больше
`MAX_AUDIO_BYTES` (25 MiB), с `Authorization: Bearer <WEBHOOK_TOKEN>`. Необязательно:

| Параметр | Что делает |
|---|---|
| `?mode=` | `proof` (по умолчанию) — корректура; `verbatim` — дословно, с повторами и оговорками; `message` — готовое письменное сообщение; `code` — продиктованные команды и код в письменной форме |
| `?to=` | назначения через запятую из `clipboard`, `telegram`, `journal`; без параметра — все; `to=` пустой — никуда, текст только в ответе |
| `Idempotency-Key:` | ключ одной записи (например, время записи): повтор с тем же ключом возвращает прежний результат без новой обработки и рассылки; тот же ключ с другим аудио — `409`. Если хотя бы одна попытка без ключа, повтором считаются те же байты аудио с теми же `mode` и `to`; ключ, добавленный при повторе, связывается с исходной записью. Разные явные ключи создают разные записи. Неудачная обработка при повторе запускается заново |

Ответы: `200` — `{"ok": true, "id", "text", "mode", "to"}`; ошибка стадии — `{"ok": false, "id", "stage",
"error", "raw"?}` с кодом `422` (речь не распознана), `502` (шлюз ответил ошибкой или не по схеме),
`504` (таймаут), `500` со стадией `prompt` (промпт или словарь не читается — ошибка раскатки). Кроме
того, все с тем же Bearer:

- `GET /vtc/<id>` — карточка диктовки: сырой текст, итог, режим, длительности стадий, статусы доставки.
  Карточки живут в памяти службы `HISTORY_TTL` (24 ч, до `HISTORY_MAX` = 100 штук) и пропадают при
  перезапуске; аудио не хранится.
- `POST /vtc/<id>/redo?to=…&mode=…&edit=1` — повтор без аудио: прежний текст в выбранные назначения;
  с `edit=1` или другим `mode` — сначала заново через редактор. Создаёт новую карточку. Пока её
  обработка или доставка не закончилась, одинаковый повтор возвращает ту же карточку без новой
  рассылки; после завершения доставки можно намеренно переслать снова. Другой режим, назначения
  или включение редактуры — отдельная операция. Ответ приходит после обработки, до конца доставки.
- `GET /vtc/stats` — с запуска службы: число диктовок, ошибки по стадиям, средняя и максимальная
  длительность приёма, распознавания и редактуры, итоги доставок по назначениям.

С Bearer `CLIPBOARD_TOKEN` (это не клиентский адрес, его зовёт слушатель на Windows):
`GET /vtc/clipboard/pending` — диктовки последних `PENDING_TTL` (12 ч), не дошедшие до буфера (work
выключен, пользователь не вошёл), `{"items": [{"id", "seq", "age_s", "text"}]}`. Отдаются, пока
слушатель не подтвердит их: `DELETE /vtc/clipboard/pending?ids=<id>,<id>` → `{"acked": [...]}`, статус
доставки в буфер — `handed`. Слушатель забирает очередь при старте (самую свежую, моложе 10 минут,
кладёт в буфер) и раз в 5 минут (только в свою историю — ярлык «Вернуть диктовку») и подтверждает
то, что записал в историю.

## Обновление и откат

Используйте целиком каталог `debian/` из одного коммита для обновления и для отката.
Из корня репозитория соберите архив `git archive --worktree-attributes <коммит> debian` и разверните
его во временный каталог на сервере. Сверьте исходники, промпты и unit со снимком перед перезапуском.
Повторите шаги [установки](#деплой-на-debian) для обновления файлов и зависимостей. Файл настроек в
`/etc/voice_to_clipboard/` и данные в `/var/lib/voice_to_clipboard/` сохраняйте отдельно от дерева кода.
Перед откатом проверьте совместимость базы с выбранной версией и сохраните резервную копию.

Обновите загруженный unit через `sudo systemctl daemon-reload`, перезапустите `voice-to-clipboard`
и проверьте готовность и статические ресурсы страницы `/vtc/review` через тот же HTTPS-прокси,
которым пользуется телефон. Для проверки распознавания и редактора отправьте тестовую запись с `to=`.
