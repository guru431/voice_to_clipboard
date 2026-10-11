# Voice to Clipboard на Debian

Сервис распознавания, редактирования и доставки диктовок.

## Цепочка

1. Клиент (Automate на Android, Shortcuts на iOS) шлёт `POST` с аудио (raw body) на endpoint сервиса.
2. Сервис → распознавание через шлюз LiteLLM (`gateway.example.test:4000/speech/transcriptions` —
   сквозной маршрут к Whisper на шлюз; так обращение попадает в учёт и арбитраж слотов карты).
3. Текст → LLM-редактор через тот же шлюз (роль `chat`) с промптом-редактором ([prompt.md](prompt.md)).
4. Доставка:
   - append в `/var/lib/voice_to_clipboard/notes.md` до ответа клиенту
   - параллельно и без ожидания — `sendMessage` в Telegram в настроенный чат и `POST` на
     Windows Clipboard API (`clipboard.example.test:8123/clipboard/`).

## Файлы

- [voice_to_clipboard.py](voice_to_clipboard.py) — FastAPI приложение.
- [prompt.md](prompt.md) — системный промпт редактора.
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

Ожидаемое: `200 OK` + JSON `{"ok": true, "text": "..."}`. Параллельно:

- появляется toast на work-станции (clipboard.example.test) и текст в её буфере обмена,
- сообщение в Telegram в настроенный чат,
- появляется новая запись в настроенном Markdown-журнале.

`curl http://voice.example.test:43171/vtc/health` — проверка живости (path под ProxyPass `/vtc/...`).

## Где взять секреты

Возьмите ключ для используемого шлюза у его администратора, для Telegram — токен своего бота.
Создайте два разных токена для `WEBHOOK_TOKEN` и `CLIPBOARD_TOKEN`. Введите их в защищённый файл
настроек. Для буфера продублируйте `CLIPBOARD_TOKEN` в окружении пользователя Windows, для
телефона добавьте `WEBHOOK_TOKEN` в заголовок `Authorization: Bearer …`.

## Адрес для клиентов

Клиенты (Automate на Android, ярлык Shortcuts на iOS — см. CLAUDE.md проекта) шлют на:

- из LAN: `http://voice.example.test:43171/vtc`
- через интернет: `https://voice.example.test/vtc` через настроенный HTTPS-прокси.

Тело — raw audio bytes с `Content-Type: audio/mp4` (или multipart с полем `file`/`data`), не больше
`MAX_AUDIO_BYTES` (25 MiB). Если в `.env` задан `WEBHOOK_TOKEN` — плюс
`Authorization: Bearer <WEBHOOK_TOKEN>`.

## Откат

Восстановите предыдущую версию сервиса из выбранного коммита.

## Не сделано (на будущее)

- **Авто-удаление старых записей** в `Voice_to_Clipboard.md` (сейчас файл растёт безгранично).
