# Приёмник буфера обмена на work: POST {"message": "...", "seq": N, "id": "..."} от debian-сервиса
# voice_to_clipboard → Set-Clipboard + toast. Ответ — JSON {ok, applied, ...}: по нему сервис
# отличает запись в буфер от отказа и от устаревшей диктовки.
# Тесты (tests/Voice_to_Clipboard.Tests.ps1) dot-source'ят файл ради функций: тогда слушатель
# не запускается.
$dotSourced = $MyInvocation.InvocationName -eq '.'

$port = 8123
# Предел тела запроса: текст от debian-сервиса занимает килобайты.
$maxBodyBytes = 1MB
# Срок приёма тела: цикл слушателя один, и медленный отправитель держал бы его сколько угодно.
# Сервис шлёт килобайты по LAN за миллисекунды.
$bodyTimeoutMs = 5000

# HtmlEncode без зависимости от System.Web
function Escape-XmlText([string]$s) {
    $s -replace '&','&amp;' -replace '<','&lt;' -replace '>','&gt;' -replace '"','&quot;' -replace "'","&apos;"
}

# Сравнение за постоянное время и с учётом регистра: -ne для строк регистронезависим и принял
# бы токен с изменённым регистром.
function Test-Bearer([string]$Header, [string]$Expected) {
    $a = [Text.Encoding]::UTF8.GetBytes($Header)
    $b = [Text.Encoding]::UTF8.GetBytes($Expected)
    $diff = $a.Length -bxor $b.Length
    for ($i = 0; $i -lt $b.Length; $i++) {
        $x = if ($i -lt $a.Length) { $a[$i] } else { 0 }
        $diff = $diff -bor ($x -bxor $b[$i])
    }
    $diff -eq 0
}

# ReadToEnd принял бы и удержал в памяти тело любого размера. Без Content-Length (chunked)
# предел проверяется по мере чтения. Status 408 — срок вышел, а чтение ещё висит: ответить
# уже нельзя, соединение обрывают (Abort).
function Read-Body($Request, [long]$MaxBytes, [int]$TimeoutMs) {
    if ($Request.ContentLength64 -gt $MaxBytes) { return @{ Status = 413 } }
    $ms = New-Object System.IO.MemoryStream
    $chunk = New-Object byte[] 65536
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $left = $TimeoutMs - $sw.ElapsedMilliseconds
        if ($left -le 0) { return @{ Status = 408 } }
        $read = $Request.InputStream.ReadAsync($chunk, 0, $chunk.Length)
        if (-not $read.Wait([int]$left)) { return @{ Status = 408 } }
        if ($read.Result -le 0) { break }
        $ms.Write($chunk, 0, $read.Result)
        if ($ms.Length -gt $MaxBytes) { return @{ Status = 413 } }
    }
    @{ Status = 200; Bytes = $ms.ToArray() }
}

# Тело — JSON {"message" (или "text"): строка, "seq": целое} либо text/plain. Прочее — 400/415,
# и ничего не копируется: прежний «fallback» клал в буфер весь JSON.
function Get-Dictation([string]$ContentType, [byte[]]$Bytes) {
    $body = [Text.Encoding]::UTF8.GetString($Bytes)
    if (-not $body.Trim()) { return @{ Status = 400; Error = 'empty body' } }
    $type = $ContentType.Split(';')[0].Trim().ToLowerInvariant()
    if ($type -eq 'text/plain') { return @{ Status = 200; Text = $body; Seq = $null } }
    if ($type -ne 'application/json') { return @{ Status = 415; Error = "unsupported content-type '$type'" } }
    try { $json = $body | ConvertFrom-Json } catch { return @{ Status = 400; Error = 'bad json' } }
    if ($json -isnot [System.Management.Automation.PSCustomObject]) { return @{ Status = 400; Error = 'json object expected' } }
    $text = if ($null -ne $json.message) { $json.message } else { $json.text }
    if ($text -isnot [string] -or -not $text.Trim()) { return @{ Status = 400; Error = "'message' must be a non-empty string" } }
    $seq = $json.seq
    if ($null -ne $seq -and $seq -isnot [int] -and $seq -isnot [long]) { return @{ Status = 400; Error = "'seq' must be an integer" } }
    @{ Status = 200; Text = $text; Seq = $seq }
}

# Буфер бывает занят другим процессом: несколько попыток, затем ошибка наружу. Без
# -ErrorAction Stop ошибка Set-Clipboard не прерывала выполнение, и отправитель получал успех.
function Set-ClipboardText([string]$Text, [int]$Attempts = 3) {
    for ($i = 1; ; $i++) {
        try { Set-Clipboard -Value $Text -ErrorAction Stop; return }
        catch {
            if ($i -ge $Attempts) { throw }
            Start-Sleep -Milliseconds 200
        }
    }
}

# Для уведомлений — BurntToast (если установлен) или встроенный toast (Windows 10/11/Server 2019+).
function Initialize-Toast {
    try {
        # Один раз (от имени администратора или текущего пользователя)
        # Install-Module BurntToast -Scope CurrentUser
        Import-Module BurntToast -ErrorAction Stop
        return $true
    } catch {
        Add-Type -AssemblyName System.Runtime.WindowsRuntime
        $null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
        $null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
        return $false
    }
}

function Show-Toast([string]$Title, [string]$Text) {
    if ($script:useBurntToast) {
        New-BurntToastNotification -Text $Title, $Text -UniqueIdentifier 'ClipboardMsg'
        return
    }
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$(Escape-XmlText $Title)</text><text>$(Escape-XmlText $Text)</text></binding></visual></toast>")
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('ClipboardServer').Show($toast)
}

# Уведомление — только сообщение пользователю: его сбой журналируется и не трогает буфер.
function Show-ToastSafe([string]$Title, [string]$Text) {
    try { Show-Toast $Title $Text; $true }
    catch { Write-Host "Toast не показан: $($_.Exception.Message)" -ForegroundColor Yellow; $false }
}

# $State.LastSeq — seq последней записанной диктовки. Поздно доставленная более ранняя (seq
# меньше) буфер не трогает: иначе медленная старая диктовка затёрла бы свежую.
function Invoke-Dictation([hashtable]$Dictation, [hashtable]$State) {
    $text = $Dictation.Text
    $seq = $Dictation.Seq
    if ($null -ne $seq -and $seq -le $State.LastSeq) {
        Write-Host "Устаревшая диктовка seq=$seq (последняя $($State.LastSeq)): буфер не изменён" -ForegroundColor Yellow
        $null = Show-ToastSafe 'Устаревшая диктовка — буфер не изменён' $text
        return @{ Status = 200; Body = @{ ok = $true; applied = $false; reason = 'stale' } }
    }
    try { Set-ClipboardText $text }
    catch {
        Write-Host "Буфер обмена недоступен: $($_.Exception.Message)" -ForegroundColor Red
        return @{ Status = 503; Body = @{ ok = $false; applied = $false; error = "clipboard: $($_.Exception.Message)" } }
    }
    if ($null -ne $seq) { $State.LastSeq = $seq }
    Write-Host "Received and copied: $text"
    $toast = Show-ToastSafe 'В буфере обмена:' $text
    @{ Status = 200; Body = @{ ok = $true; applied = $true; toast = $toast } }
}

function Send-Json($Response, [int]$Status, [hashtable]$Body) {
    $bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json $Body -Compress))
    $Response.StatusCode = $Status
    $Response.ContentType = 'application/json; charset=utf-8'
    $Response.ContentLength64 = $bytes.Length
    $Response.OutputStream.Write($bytes, 0, $bytes.Length)
    $Response.Close()
}

function Invoke-Request($Request, $Response, [hashtable]$Config, [hashtable]$State) {
    if ($Request.HttpMethod -ne 'POST') {
        Send-Json $Response 405 @{ ok = $false; error = 'POST only' }
        return
    }
    if ($Config.ExpectedAuth -and -not (Test-Bearer $Request.Headers['Authorization'] $Config.ExpectedAuth)) {
        Write-Host "401 unauthorized (bad/no bearer)" -ForegroundColor Yellow
        Send-Json $Response 401 @{ ok = $false; error = 'unauthorized' }
        return
    }
    $read = Read-Body $Request $Config.MaxBytes $Config.TimeoutMs
    if ($read.Status -eq 408) {
        Write-Host "408: тело не пришло за $($Config.TimeoutMs) мс — соединение оборвано" -ForegroundColor Yellow
        $Response.Abort()
        return
    }
    if ($read.Status -eq 413) {
        Write-Host "413 payload too large (limit $($Config.MaxBytes) bytes)" -ForegroundColor Yellow
        Send-Json $Response 413 @{ ok = $false; error = 'payload too large' }
        return
    }
    $dictation = Get-Dictation $Request.ContentType $read.Bytes
    if ($dictation.Status -ne 200) {
        Write-Host "$($dictation.Status) $($dictation.Error)" -ForegroundColor Yellow
        Send-Json $Response $dictation.Status @{ ok = $false; error = $dictation.Error }
        return
    }
    $result = Invoke-Dictation $dictation $State
    Send-Json $Response $result.Status $result.Body
}

if ($dotSourced) { return }

# Тот же токен шлёт debian-сервис (CLIPBOARD_TOKEN в его .env). Пустая переменная — ошибка
# настройки, а не «auth выключена»: приём без токена — только явным CLIPBOARD_AUTH=off.
if (-not $env:CLIPBOARD_TOKEN -and $env:CLIPBOARD_AUTH -ne 'off') {
    Write-Host 'CLIPBOARD_TOKEN не задан — слушатель не стартует (без auth — только CLIPBOARD_AUTH=off)' -ForegroundColor Red
    exit 1
}
$config = @{
    ExpectedAuth = if ($env:CLIPBOARD_TOKEN) { "Bearer $($env:CLIPBOARD_TOKEN)" } else { $null }
    MaxBytes     = $maxBodyBytes
    TimeoutMs    = $bodyTimeoutMs
}
$state = @{ LastSeq = [long]0 }
if ($config.ExpectedAuth) { Write-Host "Auth: требуется Bearer-токен" } else { Write-Host "Auth: выключена (CLIPBOARD_AUTH=off)" }

$script:useBurntToast = Initialize-Toast

$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://+:$port/clipboard/")
$listener.Start()

Write-Host "Clipboard server started on port $port. Waiting for voice-to-clipboard..."

# Остановить listener при необработанной ошибке. Ctrl+C и остановку задачи отдельно не
# ловим: процесс завершается, и порт освобождается вместе с ним.
trap { $listener.Stop(); break }

while ($listener.IsListening) {
    $context = $null
    try {
        $context = $listener.GetContext()
        Invoke-Request $context.Request $context.Response $config $state
    }
    catch {
        if (!$listener.IsListening) { break }
        Write-Host "Ошибка в цикле: $($_.Exception.Message)" -ForegroundColor Red
        # Ответ не отправлен — обрываем соединение, иначе отправитель ждёт своего таймаута.
        if ($context) { try { $context.Response.Abort() } catch { } }
    }
}

$listener.Stop()
Write-Host "Clipboard server stopped."
