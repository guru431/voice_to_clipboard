# Установка сервиса на Debian

Сервис принимает аудио через FastAPI. Распознавание и редактура выполняются через указанные
в конфигурации API. Результат возвращается клиенту и доставляется в выбранные назначения
в фоне. Для каждой диктовки можно проверить статус в браузере или через API.

## Установка и первый запуск

Установите Python 3.11+ с модулем `venv`. Из корня репозитория выполните:

~~~bash
sudo install -d -m 0755 /opt/voice_to_clipboard
sudo cp debian/*.py debian/prompt*.md debian/review.* debian/requirements.txt /opt/voice_to_clipboard/
sudo python3 -m venv /opt/voice_to_clipboard/.venv
sudo /opt/voice_to_clipboard/.venv/bin/python -m pip install -r /opt/voice_to_clipboard/requirements.txt
sudo install -d -m 0750 /etc/voice_to_clipboard
sudo test -e /etc/voice_to_clipboard/voice_to_clipboard.env ||
  sudo install -m 0600 debian/voice-to-clipboard.env.example /etc/voice_to_clipboard/voice_to_clipboard.env
sudoedit /etc/voice_to_clipboard/voice_to_clipboard.env
~~~

В конфигурации укажите:

| Параметры | Значение |
| --- | --- |
| `WHISPER_URL`, `WHISPER_MODEL` | URL транскрипции и имя модели. Запрос содержит multipart-поля `file`, `model` и `response_format=json`, ответ — JSON со строкой `text`. |
| `LLM_URL`, `LLM_MODEL`, `LLM_API_KEY` | URL chat completions, имя модели и её API-ключ. Редактура ожидает текст в `choices[0].message.content`. |
| `WHISPER_API_KEY` | Отдельный ключ распознавания, если нужен. По умолчанию используется `LLM_API_KEY`. |
| `WEBHOOK_TOKEN`, `CLIPBOARD_TOKEN` | Два разных секретных токена. Первый для мобильных клиентов и браузера, второй для прямой доставки и очереди Windows. |
| `TG_BOT_TOKEN`, `TG_CHAT_ID` | Токен Telegram-бота и ID чата, если нужна отправка в Telegram. |
| `CLIPBOARD_URL` | Адрес Windows-слушателя, если нужна прямая доставка в буфер. |

Затем установите unit и проверьте готовность:

~~~bash
sudo install -m 0644 debian/voice-to-clipboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now voice-to-clipboard.service
curl -fsS http://127.0.0.1:43171/vtc/health
~~~

Для доступа с телефона направьте HTTPS-прокси на `127.0.0.1:43171`, сохранив путь `/vtc` и
заголовок `Authorization`. Лимит тела и таймаут прокси должны позволять отправку аудио и ожидание
распознавания и редактуры.

## Первая диктовка

Передайте запись через локальный адрес или свой HTTPS-домен. Этот пример отправляет текст в журнал.
Токен введите в сеансе, где запускается `curl`.

~~~bash
read -rs WEBHOOK_TOKEN
curl --fail-with-body 'http://127.0.0.1:43171/vtc?to=journal' \
  -H "Authorization: Bearer $WEBHOOK_TOKEN" \
  -H 'Content-Type: audio/mp4' \
  --data-binary @sample.m4a
unset WEBHOOK_TOKEN
~~~

Ответ содержит `id` и итоговый текст. Поле `delivery` в `GET /vtc/<id>` показывает, завершилась ли
запись. По умолчанию журнал находится в `/var/lib/voice_to_clipboard/dictations.md`.

## Настройка хранения

Журнал и SQLite по умолчанию находятся в каталоге, который создаёт параметр `StateDirectory`
в systemd. Оставьте SQLite на локальном диске. Для размещения журнала в другом каталоге
укажите `NOTES_FILE`, дайте `www-data` доступ к нему и добавьте путь в `ReadWritePaths`
через `sudo systemctl edit voice-to-clipboard`. Обновляя сервис, сохраняйте конфигурацию и
каталог состояния, обновляйте код, промпты и зависимости из одного коммита, затем перезапускайте
службу. Для резервной копии SQLite используйте SQLite backup API или остановите службу.

Для личного словаря задайте `DICTIONARY_PATH`. Строки вида «Соколова — фамилия» подсказывают
редактору написание. Строки с `#` служат комментариями. Файл должен быть читаем пользователем
сервиса `www-data`.

## API для клиентов

Запросы используют `Authorization: Bearer <WEBHOOK_TOKEN>`, кроме health и очереди Windows.

| Метод и путь | Назначение |
| --- | --- |
| `POST /vtc` | Принять raw audio или multipart с полем `file`. Параметр `mode` принимает `proof` (по умолчанию), `verbatim`, `message`, `code`. |
| `GET /vtc/<id>` | Карточка с транскрипцией, результатом, состоянием и статусами доставки. |
| `GET /vtc/recent` | Метаданные сохранённых карточек, от новых к старым. |
| `POST /vtc/<id>/revise?to=` | Создать версию из JSON со строкой `raw` (через редактор) или `text` (готовый текст). |
| `POST /vtc/<id>/redo?to=…` | Повторить с прежним результатом. `edit=1` или новый `mode` запускают редактор снова. |
| `POST /vtc/<id>/resend` | Продолжить неудавшиеся доставки. При неизвестном исходе возвращается `409` и требуется `confirm_uncertain=1` для повтора. |
| `GET /vtc/stats` | Счётчики обработки и доставок, состояние локального хранилища и очереди. |
| `GET /vtc/review` | Форма проверки в браузере. Токен вводится в форме. Можно открыть конкретную карточку по `/vtc/<id>/review`. |
| `GET /vtc/health` | Готовность сервиса и промптов. |

`to` — список из `clipboard`, `telegram`, `journal` через запятую. `POST /vtc` по умолчанию
выбирает все назначения. Пустой `to=` оставляет текст в ответе и карточке. `POST /revise`
по умолчанию создаёт версию без доставки.

Передайте уникальный `Idempotency-Key` в `POST /vtc`, `/revise` или `/redo`, чтобы безопасно
повторить тот же запрос при потере ответа. Изменение запроса под тем же ключом возвращает
`409`. Сбой редактора после распознавания возвращает исходный текст в поле `raw` и позволяет
проверить карточку.

Windows-слушатель использует `CLIPBOARD_TOKEN` для `GET /vtc/clipboard/pending` и подтверждает
сохранение через `DELETE /vtc/clipboard/pending?ids=<id>,<id>`. Порядок доставки защищает
буфер от запоздалых старых записей. Сроки хранения настраиваются через `HISTORY_TTL`,
`HISTORY_MAX` и `PENDING_TTL`. При достижении `STATE_MAX` сервис возвращает `503` и сохраняет очередь.
