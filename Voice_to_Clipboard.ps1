$port = 8123
$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://+:$port/clipboard/")
$listener.Start()

Write-Host "Clipboard server started on port $port. Waiting for voice-to-clipboard..."

# Предел тела запроса: текст от debian-сервиса занимает килобайты.
$maxBodyBytes = 1MB

# Остановить listener при необработанной ошибке. Ctrl+C и остановку задачи отдельно не
# ловим: процесс завершается, и порт освобождается вместе с ним.
trap { $listener.Stop(); break }

# Для уведомлений — пробуем BurntToast (если установлен) или встроенный toast
$useBurntToast = $false
try {
	# Один раз (от имени администратора или текущего пользователя)
	# Install-Module BurntToast -Scope CurrentUser
    Import-Module BurntToast -ErrorAction Stop
    $useBurntToast = $true
} catch {
    # Если модуль не установлен — используем встроенный toast (Windows 10/11/Server 2019+)
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
    $null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
}

# HtmlEncode без зависимости от System.Web
function Escape-XmlText([string]$s) {
    $s -replace '&','&amp;' -replace '<','&lt;' -replace '>','&gt;' -replace '"','&quot;' -replace "'","&apos;"
}

# Опциональная аутентификация: если задан $env:CLIPBOARD_TOKEN — требуем от клиента
# заголовок Authorization: Bearer <token> (тот же токен шлёт debian voice-сервис,
# см. CLIPBOARD_TOKEN в .env). Если не задан — приём открыт (доверенный LAN).
$expectedAuth = if ($env:CLIPBOARD_TOKEN) { "Bearer $($env:CLIPBOARD_TOKEN)" } else { $null }
if ($expectedAuth) { Write-Host "Auth: требуется Bearer-токен" } else { Write-Host "Auth: выключена (CLIPBOARD_TOKEN не задан)" }

while ($listener.IsListening) {
    try {
        $context = $listener.GetContext()
        $request  = $context.Request
        $response = $context.Response

        if ($expectedAuth -and $request.Headers["Authorization"] -ne $expectedAuth) {
            $response.StatusCode = 401
            $b401 = [System.Text.Encoding]::UTF8.GetBytes("unauthorized")
            $response.ContentLength64 = $b401.Length
            $response.OutputStream.Write($b401, 0, $b401.Length)
            $response.Close()
            Write-Host "401 unauthorized (bad/no bearer)" -ForegroundColor Yellow
            continue
        }

        # ReadToEnd принял бы и удержал в памяти тело любого размера. Без Content-Length
        # (chunked) предел проверяется по мере чтения.
        $tooLarge = $request.ContentLength64 -gt $maxBodyBytes
        $ms = New-Object System.IO.MemoryStream
        $chunk = New-Object byte[] 65536
        while (-not $tooLarge -and ($n = $request.InputStream.Read($chunk, 0, $chunk.Length)) -gt 0) {
            $ms.Write($chunk, 0, $n)
            $tooLarge = $ms.Length -gt $maxBodyBytes
        }
        if ($tooLarge) {
            $response.StatusCode = 413
            $b413 = [System.Text.Encoding]::UTF8.GetBytes("payload too large")
            $response.ContentLength64 = $b413.Length
            $response.OutputStream.Write($b413, 0, $b413.Length)
            $response.Close()
            Write-Host "413 payload too large (limit $maxBodyBytes bytes)" -ForegroundColor Yellow
            continue
        }
        $body = [System.Text.Encoding]::UTF8.GetString($ms.ToArray())

        if ($body.Trim()) {
            try {
                $json = $body | ConvertFrom-Json

                # Безопасное получение текста без ??
                $text = $null
                if ($json.message) { $text = $json.message }
                elseif ($json.text)   { $text = $json.text }
                else                  { $text = $body }

                if ($text) {
                    Set-Clipboard -Value $text
                    Write-Host "Received and copied: $text"

                    # Уведомление
                    if ($useBurntToast) {
                        New-BurntToastNotification `
                            -Text "В буфере обмена:", $text `
                            -UniqueIdentifier "ClipboardMsg"
                    } else {
                        # Встроенный toast
                        $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
                        $xml.LoadXml("
<toast>
    <visual>
        <binding template='ToastGeneric'>
            <text>Новое сообщение в буфере</text>
            <text>$(Escape-XmlText $text)</text>
        </binding>
    </visual>
</toast>
                        ")

                        $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
                        $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("ClipboardServer")
                        $notifier.Show($toast)
                    }
                }
            }
            catch {
                Write-Host "Ошибка парсинга JSON: $($_.Exception.Message)" -ForegroundColor Red
                # На всякий случай копируем весь body
                Set-Clipboard -Value $body
                Write-Host "Fallback: скопирован весь body"
            }
        }

        # Ответ отправителю
        $buffer = [System.Text.Encoding]::UTF8.GetBytes("OK")
        $response.ContentLength64 = $buffer.Length
        $response.OutputStream.Write($buffer, 0, $buffer.Length)
        $response.Close()
    }
    catch {
        if (!$listener.IsListening) { break }
        Write-Host "Ошибка в цикле: $($_.Exception.Message)" -ForegroundColor Red
    }
}

$listener.Stop()
Write-Host "Clipboard server stopped."
