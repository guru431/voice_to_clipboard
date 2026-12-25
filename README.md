<p align="center">
  <img src="docs/icon.svg" alt="" width="72" height="72">
</p>

<h1 align="center">Voice to Clipboard</h1>

<p align="center">
  <strong>Dictate on your phone. Press Ctrl+V on Windows.</strong><br>
  Your server turns speech into text for the Windows clipboard, Telegram or a Markdown journal.
</p>

<p align="center">
  <strong>English</strong> · <a href="README.ru.md">Русский</a><br>
  <a href="#features">Features</a> · <a href="#screenshots">Screenshots</a> ·
  <a href="#getting-started">Getting started</a> · <a href="#documentation">Documentation</a>
</p>

[![A spoken invitation on the left and a message ready to send on the right, with Windows and Telegram selected](docs/screenshots/review.png)](docs/screenshots/review.png)

*An invitation to a photo walk, before and after editing. The [gallery](docs/screenshots/README.md) shows the real interface with fictional English and Russian examples. The controls and the supplied editing prompts are in Russian.*

## Features

Record directly on the HTTPS review page at `/vtc/review`. Open **Записать с микрофона** (Record from microphone), select a mode and start recording. The default is a draft with no delivery. You can also send audio with **Shortcuts on iOS** or **Automate on Android**.

### Choose how much to edit

| Mode | How the text changes |
| --- | --- |
| [`proof`](debian/prompt.md) · default | Fixes punctuation, grammar and obvious recognition errors. Removes false starts and repetitions.<br>“the the path is open again” → “The path is open again.” |
| [`verbatim`](debian/prompt-verbatim.md) | Adds punctuation while keeping hesitations, repetitions and word order.<br>“we can we can walk” → “We can, we can walk.” |
| [`message`](debian/prompt-message.md) | Organizes speech into paragraphs or a list, as in the invitation above. |
| [`code`](debian/prompt-code.md) | Writes out spoken commands, file names and symbols as text.<br>“git status dash dash short” → `git status --short` |

Add names and technical terms to a private dictionary. The service reads it each time it calls the editor. Results depend on your models and the language of the recording.

### Check the details before sending

- Compare the transcript, earlier versions and alternate edits. Inspect changes to numbers, dates, negations and missing passages. Restore a fragment or undo the last replacement. With dictionary editing enabled, select a term and click **+ В словарь**.
- Fix the transcript and run the editor again, or edit the final text directly. Saving creates a new version and keeps the original available in history.
- Choose **Windows clipboard**, **Telegram**, **Markdown journal** or any combination. The journal appends a timestamped entry to a local file that can be part of a Nextcloud folder.

### Pick up where you left off

- **PC offline?** The server queues missed clipboard deliveries for up to 12 hours by default. The listener checks at sign-in and every five minutes. A late dictation cannot overwrite a newer one.
- **Copied something else?** Open **Вернуть диктовку** (Restore dictation) from the Windows Start menu. Filter unread entries, copy one again or pause automatic copying and notifications for an hour.
- **Only one destination failed?** Retry just that delivery. Long Telegram messages resume at the first unconfirmed part. If the last attempt may have succeeded, the page asks before risking a duplicate.

## Screenshots

The meeting time changed from **18:30** to **18:00** in a draft. The comparison catches it. After the correction, Telegram receives the message while the PC is offline. The retry panel offers only the clipboard.

| **Restore the original time** | **Retry delivery to Windows** |
| --- | --- |
| [![The comparison highlights 18:30 and 18:00 side by side](docs/screenshots/compare.png)](docs/screenshots/compare.png) | [![Telegram succeeded and the saved message is ready to retry on Windows](docs/screenshots/resend.png)](docs/screenshots/resend.png) |

**On a phone** you can find a draft, edit the invitation and check which destinations received it.

<p align="center">
  <a href="docs/screenshots/queue-mobile.png"><img src="docs/screenshots/queue-mobile.png" alt="Draft filter and one queued clipboard delivery" width="228"></a>
  <a href="docs/screenshots/message-mobile.png"><img src="docs/screenshots/message-mobile.png" alt="Edited invitation on a phone" width="228"></a>
  <a href="docs/screenshots/delivery-mobile.png"><img src="docs/screenshots/delivery-mobile.png" alt="Clipboard and Telegram confirmed, journal skipped" width="228"></a>
</p>

**On Windows** the history window lists only dictations handled by the listener. It does not collect other clipboard contents.

[![Windows dictation history with the meeting time selected and three unread notes](docs/screenshots/history.png)](docs/screenshots/history.png)

[Open the full gallery and walkthrough](docs/screenshots/README.md) or click any screenshot to view it at full size.

## Getting started

The repository contains a **Debian service** and a **Windows listener**. You provide the model endpoints.

| Component | Setup |
| --- | --- |
| Server | Python 3.11+, FastAPI, systemd, local storage for SQLite and an HTTPS reverse proxy for `/vtc`. |
| Models | The template uses OpenAI-compatible endpoints at `127.0.0.1:8000` with `whisper-1` and `chat`. Supply your own addresses, models and credentials. |
| Windows | Windows PowerShell 5.1, an interactive user session and a reverse SSH tunnel or WireGuard. |
| Other destinations | For Telegram, supply a bot token and chat ID. For the journal, choose a writable Markdown file and allow its directory in the systemd unit. |

1. Follow the [Debian installation guide](debian/README.md#деплой-на-debian) (in Russian). Replace the installation-specific addresses, paths and chat ID in the [settings template](debian/voice-to-clipboard.env.example). Set separate `WEBHOOK_TOKEN` and `CLIPBOARD_TOKEN` values. Keep the filled file in `/etc/voice_to_clipboard/` and check `GET /vtc/health` after startup.
2. Follow the [Windows setup guide](docs/operations.md#приёмник-на-work) to store `CLIPBOARD_TOKEN` and a separate `CLIPBOARD_PULL_TOKEN` with DPAPI. Set an HTTPS `VTC_PENDING_URL`. The server sends text to `http://127.0.0.1:8123/clipboard/` through a reverse SSH tunnel by default.
3. Keep both PowerShell files together. Run [Voice_to_Clipboard_task.ps1](Voice_to_Clipboard_task.ps1) as administrator for the intended user, then start or restart the `Voice_to_Clipboard` task in that user's session. The installer also creates the Start menu shortcut.

### Try a draft first

With `WEBHOOK_TOKEN` set in your PowerShell session, replace the example host and use a short recording. The default upload limit is **25 MiB**.

```powershell
$base = 'https://voice.example.org'
$headers = @{ Authorization = "Bearer $env:WEBHOOK_TOKEN" }
$draft = Invoke-RestMethod -Method Post -Uri "$base/vtc?mode=message&to=" `
    -Headers $headers -ContentType 'audio/mp4' -InFile .\sample.m4a
$draft.text
"$base/vtc/$($draft.id)/review"
```

Open the printed URL, enter the webhook token in **Токен доступа** and click **Открыть** (Open). Review the text, select the destinations and click **Отправить готовый текст** (Send). Check **Обновить статус** (Refresh status) for the outcome at each destination. The initial response arrives before delivery finishes.

| Request | Result |
| --- | --- |
| `POST /vtc?mode=message&to=` | Save a draft for review. No delivery. |
| `POST /vtc?wait=0&to=` | Accept audio for background processing and return a draft ID. |
| `POST /vtc?to=clipboard` | Proofread and copy to Windows. |
| `POST /vtc?to=clipboard,telegram` | Copy to Windows and send to Telegram. |
| `POST /vtc` | **Omitting `to` selects all three destinations**, including the journal. |

On your phone, configure **Record Audio → Get Contents of URL** in Shortcuts or **Record audio → HTTP request** in Automate. Send the recording as the POST body with the same URL, content type and authorization header as above. Keep the token out of the URL and exported shortcuts. When retrying an upload, reuse one `Idempotency-Key` per recording.

## Architecture

```mermaid
flowchart LR
    Phone["Phone shortcut"] -->|Audio| API["FastAPI on Debian"]
    Browser["Review page"] <--> API
    API <-->|Audio / transcript| ASR["Speech recognition"]
    API <-->|Transcript / edited text| LLM["LLM editor"]
    API <--> DB[("Local SQLite")]
    API <-->|Push / catch-up| PC["Windows listener"]
    API --> TG["Telegram bot"]
    API --> MD["Markdown journal"]
```

**Data and privacy.** The service sends audio to the speech endpoint and text, including any dictionary entries, to the editor. It stores transcripts, versions and delivery progress in SQLite without saving audio. By default, completed history is limited to 100 entries or 24 hours, with separate protection for pending clipboard deliveries. Windows history, Telegram, the journal and model providers have their own retention policies. With WHISPER_USE_DICTIONARY_PROMPT enabled, the speech endpoint also receives dictionary terms.

### Development

Run the fast service tests from the repository root on Windows. Install Node.js 18 or later to include the review page tests.

```powershell
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q
```

The fast tests use temporary databases and simulated services. [PowerShell tests](tests/Voice_to_Clipboard.Tests.ps1) cover the listener and [task installer](tests/Voice_to_Clipboard_task.Tests.ps1) with Pester 5.5 or later. [Live checks](tests/test_live.py) run separately and require explicit configuration.

## Documentation

| Read this | For |
| --- | --- |
| [Русское описание](README.ru.md) | The complete overview in Russian |
| [Screenshot gallery](docs/screenshots/README.md) | Desktop, mobile and Windows examples in both languages |
| [Client API](debian/README.md#api-для-клиентов) | Upload formats, history, revisions, retries and error responses (Russian) |
| [Deployment and rollback](debian/README.md#обновление-и-откат) | Updating the service and verifying a revision (Russian) |
| [Windows listener](Voice_to_Clipboard.ps1) | Clipboard delivery, notifications, local history and recovery |
| [Operations](docs/operations.md) | Windows setup, mobile clients, dependencies (Russian) |
| [Maintainer instructions](CLAUDE.md#тесты) | Python and PowerShell test commands (Russian) |

## Contributors

[Codex](https://github.com/codex) and [Claude](https://github.com/claude) assist with this project.
