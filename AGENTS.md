# Voice to Clipboard

- `debian/voice_to_clipboard.py` содержит приложение FastAPI, `debian/review.*` — страницу проверки.
- `Voice_to_Clipboard.ps1` принимает диктовки. `Voice_to_Clipboard_task.ps1` устанавливает задачу Windows.
- Перед изменением установки сверяйтесь с `debian/README.md` и `docs/operations.md`.
- Держите ключи, заполненные файлы окружения, аудиозаписи и экспорты мобильных клиентов вне Git.
- Сохраняйте PowerShell-файлы в UTF-8 с BOM, весь `debian/` в UTF-8 с LF.
