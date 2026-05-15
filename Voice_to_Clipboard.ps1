$port = 8123
$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://+:$port/clipboard/")
$listener.Start()

Write-Host "Clipboard server started on port $port. Waiting for n8n..."

# Корректное завершение при Ctrl+C или остановке процесса
$null = Register-ObjectEvent -InputObject ([Console]) -EventName CancelKeyPress -Action {
    $event.Cancel = $true
    $listener.Stop()
}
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

while ($listener.IsListening) {
    try {
        $context = $listener.GetContext()
        $request  = $context.Request
        $response = $context.Response

        $reader = New-Object System.IO.StreamReader($request.InputStream)
        $body = $reader.ReadToEnd()
        $reader.Close()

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

        # Ответ n8n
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
