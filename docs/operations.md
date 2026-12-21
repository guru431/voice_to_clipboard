# Эксплуатация Voice to Clipboard

Читайте этот документ при настройке Windows, мобильных клиентов, шлюза или сетевых привязок.
Установка сервиса, API и проверка при обновлении или откате описаны в [руководстве Debian](../debian/README.md).

## Где работает проект

| Компонент | Размещение и роль |
| --- | --- |
| [Сервис FastAPI](../debian/voice_to_clipboard.py) | debian `voice.example.test`, `/opt/voice_to_clipboard/`, порт `43171`. [Unit](../debian/voice-to-clipboard.service) запускает uvicorn от `www-data`. |
| [Страница проверки](../debian/review.html) | `/vtc/review` и `/vtc/<id>/review`, логика в [review.js](../debian/review.js), стили в [review.css](../debian/review.css). |
| [Слушатель](../Voice_to_Clipboard.ps1) | Windows `clipboard.example.test`, `%UserProfile%\Voice_to_Clipboard.ps1`, `:8123/clipboard/`. Принимает текст и забирает отложенную очередь. |
| [Установщик](../Voice_to_Clipboard_task.ps1) | Регистрирует задачу `Voice_to_Clipboard`, резервирует префикс HTTP для её пользователя и ставит ярлык «Вернуть диктовку». |

## Приёмник на work

Оба скрипта положите рядом и запустите установщик в повышенном Windows PowerShell.
Задайте `CLIPBOARD_TOKEN` в окружении пользователя Windows
с тем же значением, что на debian. `VTC_PENDING_URL` задаёт полный адрес `/vtc/clipboard/pending`.
Обновление требует утверждённой версии скриптов и разрешения на работу с задачей.

```powershell
# На Windows, из каталога с обоими скриптами.
powershell -NoProfile -ExecutionPolicy Bypass -File .\Voice_to_Clipboard_task.ps1 -User 'COMPUTER\username'
# При первом запуске достаточно Start-ScheduledTask. При обновлении остановите старый экземпляр.
Stop-ScheduledTask -TaskPath '\' -TaskName Voice_to_Clipboard
Start-ScheduledTask -TaskPath '\' -TaskName Voice_to_Clipboard
Get-ScheduledTask -TaskPath '\' -TaskName Voice_to_Clipboard | Select-Object State, Principal, Actions
```

Проверьте `Interactive` / `Limited`, запуск в сеансе пользователя и совпадение файла в профиле
с версией, которую выложили. Повышение при установке нужно для настройки URLACL
`http://+:8123/clipboard/` на SID, задача запускается при входе, скрыто и без пароля. Для миграции
старой задачи с `Highest` и после обновления установщика запускайте его заново. Запуск в session 0
лишает пользователя буфера и уведомлений. Для отката используйте оба скрипта выбранной версии и
повторите проверки задачи. Существующая история остаётся в профиле.

Ярлык «Вернуть диктовку» вызывает слушатель с `-Restore`. История хранится в
`%LocalAppData%\Voice_to_Clipboard\history.json`, граница порядка записей — в `history.json.seq`.
Слушатель читает очередь с Bearer `CLIPBOARD_TOKEN` и подтверждает запись после атомарного сохранения.
Поведение очереди и идентификатора `seq` описано в [API для клиентов](../debian/README.md#api-для-клиентов).

## Мобильные клиенты

Телефон отправляет `POST` на `https://voice.example.test/vtc` с сырым аудио и заголовком
`Authorization: Bearer <WEBHOOK_TOKEN>`. Apache на debian передаёт запросы на `127.0.0.1:43171`.

- iOS Shortcuts. «Записать аудио» (начать сразу) → «Получить содержимое URL», метод POST,
  тело «Файл» = «Записанное аудио». Если файл не передан, API отвечает `400` «пустое тело запроса»,
  в журнале появляется `reject` с метаданными запроса.
- Android Automate. Запись в `Automate/recording.m4a` → HTTP POST с `Content-Type: audio/mp4`.
- Экспорты с токеном храните вне Git. [.gitignore](../.gitignore) исключает оба формата.

Для новой настройки начните с [черновика без отправки](../README.ru.md#первая-диктовка-без-отправки).

## Внешние зависимости

Настройте URL и модель распознавания (`WHISPER_URL`, `WHISPER_MODEL`) и редактор (`LLM_URL`,
`LLM_MODEL`). Если один шлюз принимает оба запроса с одним ключом, достаточно `LLM_API_KEY`.
Для отдельного ключа распознавания задайте `WHISPER_API_KEY`.

Для Telegram задайте `TG_BOT_TOKEN` и `TG_CHAT_ID`. Для журнала NextCloud укажите доступный
на запись путь в `NOTES_FILE` и разрешите этот каталог в drop-in systemd.

## История проекта

Прежний процесс диктовки использовал n8n. FastAPI-сервис объединяет распознавание, редактирование
и доставку. Слушатель Windows запускается в интерактивном сеансе, чтобы получать доступ к буферу
обмена и показывать уведомления.
