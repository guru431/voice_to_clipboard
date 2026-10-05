# Voice to Clipboard

Запуск и публичные настройки описаны в [руководстве Debian](debian/README.md).
Секреты задавайте через окружение. Для локальных тестов используйте имитации получателей.

## Тесты

Установите зависимости из `requirements-dev.txt` и запустите `python -m pytest -q`.
Для сценариев Windows используйте `Invoke-Pester -Path tests` в PowerShell с Pester 5.5+.
Проверки с настоящими сервисами требуют отдельных настроек, указанных в `tests/test_live.py`.
