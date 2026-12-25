# Voice to Clipboard

Запуск и публичные настройки описаны в [руководстве Debian](debian/README.md).
Секреты задавайте через окружение. Для локальных тестов используйте имитации получателей.

## Тесты

Используйте Python 3.11+, Node.js 18+ и зависимости из `requirements-dev.txt`. Быстрый набор — `python -m pytest -q`.
Для Windows используйте PowerShell 5.1 и Pester 5.5+. Установите через `Install-Module Pester -MinimumVersion 5.5 -Scope CurrentUser`, откройте новый PowerShell и выполните `Import-Module Pester -MinimumVersion 5.5`. Быстрый набор — `Invoke-Pester -Path tests -ExcludeTag Integration`. Полный локальный набор с loopback HttpListener и вторым процессом — `Invoke-Pester -Path tests`.
Проверка Chrome с имитацией микрофона и локальным TestClient требует Playwright для Python и установленного Chrome. Запуск — `python -m pytest -q -m integration tests/test_review_api.py`.
Проверки с настоящими сервисами требуют отдельных настроек, указанных в `tests/test_live.py`.
