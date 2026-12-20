# Voice to Clipboard · Screenshots / Скриншоты

[English overview](../../README.md) · [Русское описание](../../README.ru.md)

A photographer dictates an invitation to a Saturday walk. Follow the message from a rough transcript to the Windows clipboard. Click any image to open the full-size PNG.

Фотограф диктует приглашение на субботнюю прогулку. На снимках виден весь путь от расшифровки до буфера Windows. Нажмите на снимок, чтобы открыть PNG в полном размере.

| English example | Пример на русском | What to look for · На что обратить внимание |
| --- | --- | --- |
| [![Transcript and edited invitation](review.png)](review.png) | [![Расшифровка и готовое приглашение](ru/review.png)](ru/review.png) | **Review.** The editor removes hesitations and breaks the invitation into paragraphs.<br><br>**Проверка.** Редактор убирает оговорки и разбивает приглашение на абзацы. |
| [![Highlighted meeting time](compare.png)](compare.png) | [![Сравнение времени встречи](ru/compare.png)](ru/compare.png) | **Compare.** A manual edit changed 18:30 to 18:00. Restore the original time in one click.<br><br>**Сравнение.** При ручной правке 18:30 заменили на 18:00. Исходное время можно вернуть одним нажатием. |
| [![Retry for the clipboard only](resend.png)](resend.png) | [![Досылка только в буфер](ru/resend.png)](ru/resend.png) | **Retry.** Telegram confirmed receipt. Only the clipboard needs another attempt.<br><br>**Досылка.** Telegram подтвердил получение. Повторная попытка нужна только для буфера обмена. |
| [![Choose a note in Windows](history.png)](history.png) | [![Выбор записи из истории Windows](ru/history.png)](ru/history.png) | **Windows history.** Select a note to copy or mark as read. The second checkbox pauses automatic copying for an hour.<br><br>**История Windows.** Выбранную заметку можно скопировать или отметить прочитанной. Второй флажок отключает копирование на час. |

## On a phone · На телефоне

<p align="center">
  <a href="queue-mobile.png"><img src="queue-mobile.png" alt="Drafts and queue / Черновики и очередь" width="178"></a>
  <a href="message-mobile.png"><img src="message-mobile.png" alt="English invitation / Приглашение на английском" width="178"></a>
  <a href="ru/message-mobile.png"><img src="ru/message-mobile.png" alt="Russian invitation / Приглашение на русском" width="178"></a>
  <a href="delivery-mobile.png"><img src="delivery-mobile.png" alt="Delivery results / Итоги доставки" width="178"></a>
</p>

The first view shows the draft filter and one pending clipboard delivery. The middle views show the invitation in each language. The last view confirms delivery to Windows and Telegram. The journal was left unchecked.

На первом снимке выбран фильтр черновиков, в очереди буфера одна запись. В центре приглашение на двух языках. На последнем снимке видны подтверждения от Windows и Telegram. Журнал при отправке не выбирали.

## Try the comparison · Как повторить сравнение

**English**

1. [Create a draft](../../README.md#try-a-draft-first) with a time written as `18:30` in the transcript. Open the review URL and enter the webhook token.
2. Change just the time in the right-hand field to `18:00`. Expand **Сравнить формулировки** (Compare wording).
3. Click **Вернуть фрагмент в готовый текст** (Restore passage) to put `18:30` back. You can leave the draft unsent.

**Русский**

1. [Создайте черновик](../../README.ru.md#первая-диктовка-без-отправки) со временем `18:30` в расшифровке. Откройте страницу проверки и введите токен доступа.
2. В правом поле измените только время на `18:00`. Раскройте **«Сравнить формулировки»**.
3. Нажмите **«Вернуть фрагмент в готовый текст»**. Время снова станет `18:30`. Черновик можно оставить без отправки.

## How these were captured · Как сделаны снимки

The [review page](../../debian/review.html) ran in Chrome with the real FastAPI routes, a temporary SQLite database and simulated model and delivery responses. The desktop and phone views show sections of the page at 1024 and 412 CSS pixels wide. The [Windows history window](../../Voice_to_Clipboard.ps1) used fictional notes. All controls are shown in their original Russian.

[Страницу проверки](../../debian/review.html) открыли в Chrome с настоящим API сервиса и временной базой SQLite. Модели и получателей заменили тестовыми ответами. Снимки показывают фрагменты страницы при ширине окна 1024 и 412 CSS-пикселей. Для [окна истории Windows](../../Voice_to_Clipboard.ps1) взяли вымышленные заметки. Подписи элементов интерфейса оставлены на русском языке.
