# Приёмник буфера обмена на work: POST {"message": "...", "seq": N, "id": "..."} от debian-сервиса
# voice_to_clipboard → Set-Clipboard + toast. Ответ — JSON {ok, applied, ...}: по нему сервис
# отличает запись в буфер от отказа и от устаревшей диктовки.
# -Restore — не слушатель, а выбор одной из последних диктовок обратно в буфер (ярлык «Вернуть
# диктовку» в меню «Пуск», его ставит Voice_to_Clipboard_task.ps1).
# Тесты (tests/Voice_to_Clipboard.Tests.ps1) dot-source'ят файл ради функций: тогда слушатель
# не запускается.
param([switch]$Restore)
$dotSourced = $MyInvocation.InvocationName -eq '.'

$port = 8123
# Предел тела запроса: текст от debian-сервиса занимает килобайты.
$maxBodyBytes = 1MB
# Срок приёма тела: цикл слушателя один, и медленный отправитель держал бы его сколько угодно.
# Сервис шлёт килобайты по LAN за миллисекунды.
$bodyTimeoutMs = 5000
# Диктовки, не дошедшие до буфера, пока слушатель не работал, сервис отдаёт по этому адресу;
# слушатель забирает их при старте и раз в $pendingEveryMs.
$pendingUrl = $env:VTC_PENDING_URL
$pendingEveryMs = 300000
# Сам в буфер — только самая свежая из них, моложе стольких секунд и только при старте: позже
# пользователь уже работает с буфером, и запоздалая диктовка затёрла бы его.
$autoApplyMaxAgeS = 600
# История диктовок приложения (не произвольного содержимого буфера) для «Вернуть диктовку».
$historyPath = Join-Path $env:LOCALAPPDATA 'Voice_to_Clipboard\history.json'
$historyMax = 20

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
    if ($type -eq 'text/plain') { return @{ Status = 200; Text = $body; Seq = $null; Id = $null } }
    if ($type -ne 'application/json') { return @{ Status = 415; Error = "unsupported content-type '$type'" } }
    try { $json = $body | ConvertFrom-Json } catch { return @{ Status = 400; Error = 'bad json' } }
    if ($json -isnot [System.Management.Automation.PSCustomObject]) { return @{ Status = 400; Error = 'json object expected' } }
    $text = if ($null -ne $json.message) { $json.message } else { $json.text }
    if ($text -isnot [string] -or -not $text.Trim()) { return @{ Status = 400; Error = "'message' must be a non-empty string" } }
    $seq = $json.seq
    if ($null -ne $seq -and $seq -isnot [int] -and $seq -isnot [long]) { return @{ Status = 400; Error = "'seq' must be an integer" } }
    @{ Status = 200; Text = $text; Seq = $seq; Id = [string]$json.id }
}

function Read-History([string]$Path, [switch]$Strict) {
    if (-not (Test-Path -LiteralPath $Path)) { return @() }
    try { @(([IO.File]::ReadAllText($Path, [Text.Encoding]::UTF8) | ConvertFrom-Json).items) }
    catch { if ($Strict) { throw }; Write-Host "История не читается: $($_.Exception.Message)" -ForegroundColor Yellow; @() }
}

# Новые записи — в начало, без повторов по id (диктовка могла прийти и напрямую, и из очереди),
# Не больше $Max прочитанных; импорт очереди сохраняется целиком до явного выбора пользователем.
function Write-LocalFile([string]$Path, [string]$Text) {
    $dir = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force -ErrorAction Stop | Out-Null }
    try {
        for ($attempt = 1; ; $attempt++) {
            try {
                [IO.File]::WriteAllText("$Path.tmp", $Text, (New-Object Text.UTF8Encoding $false))
                if ([IO.File]::Exists($Path)) { [IO.File]::Replace("$Path.tmp", $Path, [NullString]::Value) }
                else { [IO.File]::Move("$Path.tmp", $Path) }
                break
            } catch [IO.IOException] {
                # Windows can briefly refuse replacement (sharing violation / error 1175).
                # Recreate the temporary file on retry; a persistent failure still propagates.
                if ($attempt -ge 3) { throw }
                Start-Sleep -Milliseconds 50
            }
        }
    } finally {
        if ([IO.File]::Exists("$Path.tmp")) { Remove-Item -LiteralPath "$Path.tmp" -ErrorAction SilentlyContinue }
    }
}

function Add-History([string]$Path, [object[]]$Items, [int]$Max) {
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $key = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes([IO.Path]::GetFullPath($Path).ToLowerInvariant()))) }
    finally { $hash.Dispose() }
    $mutex = New-Object Threading.Mutex($false, "Local\VoiceHistory-$key")
    $held = $false
    try {
        try { $held = $mutex.WaitOne(2000) }
        catch [Threading.AbandonedMutexException] { $held = $true }
        if (-not $held) { throw 'History is busy' }
        $seen = New-Object 'System.Collections.Generic.HashSet[string]'
        $ordered = @(@($Items) + @(Read-History $Path -Strict) |
            Where-Object { -not $_.id -or $seen.Add([string]$_.id) } |
            Sort-Object { [long]$_.seq } -Descending)
        $read = 0
        $keep = @($ordered | Where-Object { if ($_.unread) { $true } else { $read++; $read -le $Max } })
        Write-LocalFile $Path (ConvertTo-Json @{ items = $keep } -Depth 3)
    } finally {
        if ($held) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

function New-ListenerState([string]$Path, [int]$Max) {
    $last = [long]0
    if ([IO.File]::Exists("$Path.seq")) {
        $last = [long][IO.File]::ReadAllText("$Path.seq")
        if ($last -lt 0) { throw 'Invalid persisted seq' }
    }
    # Только явная отметка применения: запись из очереди сама по себе буфер не меняла.
    foreach ($item in @(Read-History $Path)) {
        if ($item.applied -and [long]$item.seq -gt $last) { $last = [long]$item.seq }
    }
    @{ LastSeq = $last; HistoryPath = $Path; HistoryMax = $Max }
}

function Save-LastSeq([hashtable]$State, [long]$Seq) {
    $State.LastSeq = $Seq
    Write-LocalFile "$($State.HistoryPath).seq" ([string]$Seq)
}

function Add-HistorySafe([hashtable]$State, [object[]]$Items) {
    try { Add-History $State.HistoryPath $Items $State.HistoryMax }
    catch { Write-Host "История не записана: $($_.Exception.Message)" -ForegroundColor Yellow }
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
    # seq сервиса — микросекунды эпохи; у диктовки без него в истории — то же от текущего времени.
    $entry = @{ id = $Dictation.Id; received = (Get-Date).ToString('s'); text = $text
                seq = $(if ($null -ne $seq) { $seq } else { [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() * 1000 }) }
    if ($null -ne $seq -and $seq -le $State.LastSeq) {
        try { Save-LastSeq $State $State.LastSeq }
        catch { return @{ Status = 503; Body = @{ ok = $false; applied = $false; error = 'seq not saved' } } }
        Write-Host "Устаревшая диктовка seq=$seq (последняя $($State.LastSeq)): буфер не изменён" -ForegroundColor Yellow
        Add-HistorySafe $State @($entry)
        $null = Show-ToastSafe 'Устаревшая диктовка — буфер не изменён' $text
        return @{ Status = 200; Body = @{ ok = $true; applied = $false; reason = 'stale' } }
    }
    try { Set-ClipboardText $text }
    catch {
        Write-Host "Буфер обмена недоступен: $($_.Exception.Message)" -ForegroundColor Red
        return @{ Status = 503; Body = @{ ok = $false; applied = $false; error = "clipboard: $($_.Exception.Message)" } }
    }
    if ($null -ne $seq) {
        try { Save-LastSeq $State $seq }
        catch { return @{ Status = 503; Body = @{ ok = $false; applied = $true; error = 'seq not saved' } } }
    }
    $entry.applied = $true
    Add-HistorySafe $State @($entry)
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

# Ответ сервиса — UTF-8 без charset в Content-Type: Invoke-RestMethod в PS 5.1 прочёл бы его
# как ISO-8859-1, поэтому тело декодируется явно.
function Get-Pending([string]$Url, [string]$Auth) {
    $headers = @{}
    if ($Auth) { $headers.Authorization = $Auth }
    $r = Invoke-WebRequest -Uri $Url -Headers $headers -TimeoutSec 10 -UseBasicParsing
    @(([Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray()) | ConvertFrom-Json).items)
}

# Подтверждение сервису: записанное в историю он больше не отдаёт.
function Confirm-Pending([string]$Url, [string]$Auth, [string[]]$Ids) {
    $headers = @{}
    if ($Auth) { $headers.Authorization = $Auth }
    $null = Invoke-WebRequest -Uri "${Url}?ids=$($Ids -join ',')" -Method Delete -Headers $headers -TimeoutSec 10 -UseBasicParsing
}

# Диктовки, не дошедшие до буфера, пока слушатель не работал (work выключен, пользователь не
# вошёл), — в историю. С -AutoApply (только при старте) самая свежая из них идёт и в буфер, если
# она моложе $MaxAgeS и новее последней записанной; остальное достаёт «Вернуть диктовку».
# Записанное в историю подтверждается сервису; без подтверждения он отдаст его снова.
function Sync-Pending([string]$Url, [string]$Auth, [hashtable]$State, [switch]$AutoApply, [int]$MaxAgeS = 600) {
    if (-not $Url) { return }
    try { $all = @(Get-Pending $Url $Auth) }
    catch { Write-Host "Очередь недоставленного недоступна: $($_.Exception.Message)" -ForegroundColor Yellow; return }
    if ($all.Count -eq 0) { return }
    # Уже записанные в историю (прежнее подтверждение не дошло, или диктовка дошла напрямую, а
    # потерялся ответ слушателя) только подтверждаются — без буфера и уведомления.
    $known = @(Read-History $State.HistoryPath | ForEach-Object { [string]$_.id })
    $items = @($all | Where-Object { $known -notcontains [string]$_.id })
    $now = Get-Date
    try {
        if ($items.Count -gt 0) {
            Add-History $State.HistoryPath @($items | ForEach-Object {
                @{ id = $_.id; seq = [long]$_.seq; received = $now.AddSeconds(-[double]$_.age_s).ToString('s'); text = $_.text; unread = $true } }) $State.HistoryMax
        }
        Confirm-Pending $Url $Auth @($all | ForEach-Object { [string]$_.id })
    } catch { Write-Host "Очередь не подтверждена, сервис отдаст её снова: $($_.Exception.Message)" -ForegroundColor Yellow; return }
    if ($items.Count -eq 0) { return }
    $newest = $items | Sort-Object { [long]$_.seq } | Select-Object -Last 1
    $applied = $false
    if ($AutoApply -and [double]$newest.age_s -le $MaxAgeS -and [long]$newest.seq -gt $State.LastSeq) {
        try {
            Set-ClipboardText $newest.text
            Save-LastSeq $State ([long]$newest.seq)
            $applied = $true
        } catch { Write-Host "Буфер обмена недоступен: $($_.Exception.Message)" -ForegroundColor Red }
    }
    Write-Host "Из очереди: $($items.Count), в буфер: $applied"
    $rest = $items.Count - [int]$applied
    if ($applied) {
        $title = 'В буфере — диктовка, пришедшая без вас'
        if ($rest) { $title += " (ещё $rest — «Вернуть диктовку»)" }
        $null = Show-ToastSafe $title $newest.text
    } else {
        $null = Show-ToastSafe "Не дошли до буфера: $rest" 'Взять в буфер — ярлык «Вернуть диктовку» в меню «Пуск»'
    }
}

# «Вернуть диктовку»: выбор одной из последних диктовок приложения → в буфер.
function Invoke-Restore([string]$Path) {
    $rows = @(Read-History $Path | ForEach-Object { [pscustomobject]@{ Id = $_.id; 'Время' = $_.received; 'Текст' = $_.text } })
    if ($rows.Count -eq 0) {
        $null = Show-ToastSafe 'Вернуть диктовку' 'История диктовок пуста'
        return
    }
    $pick = $rows | Out-GridView -Title 'Вернуть диктовку в буфер обмена' -OutputMode Single
    if (-not $pick) { return }
    Set-ClipboardText $pick.'Текст'
    # Явно выбранная запись больше не защищена как непрочитанная.
    foreach ($item in @(Read-History $Path)) {
        if ($item.id -eq $pick.Id) {
            $item | Add-Member -NotePropertyName unread -NotePropertyValue $false -Force
            Add-HistorySafe @{ HistoryPath = $Path; HistoryMax = $historyMax } @($item)
            break
        }
    }
    $null = Show-ToastSafe 'В буфере обмена:' $pick.'Текст'
}

if ($dotSourced) { return }

$script:useBurntToast = Initialize-Toast
if ($Restore) {
    Invoke-Restore $historyPath
    exit 0
}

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
$state = New-ListenerState $historyPath $historyMax
if ($config.ExpectedAuth) { Write-Host "Auth: требуется Bearer-токен" } else { Write-Host "Auth: выключена (CLIPBOARD_AUTH=off)" }

$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://+:$port/clipboard/")
$listener.Start()

Write-Host "Clipboard server started on port $port. Waiting for voice-to-clipboard..."

# Остановить listener при необработанной ошибке. Ctrl+C и остановку задачи отдельно не
# ловим: процесс завершается, и порт освобождается вместе с ним.
trap { $listener.Stop(); break }

# Слушатель уже принимает: свежая прямая доставка, пришедшая во время забора очереди, ляжет в
# буфер после него, а более ранняя из очереди по seq её не перебьёт.
Sync-Pending $pendingUrl $config.ExpectedAuth $state -AutoApply -MaxAgeS $autoApplyMaxAgeS

while ($listener.IsListening) {
    $context = $null
    try {
        # Пока запросов нет — раз в $pendingEveryMs забрать недоставленное (work просыпался,
        # слушатель перезапускался): только в историю, буфер не трогается.
        $wait = $listener.BeginGetContext($null, $null)
        while (-not $wait.AsyncWaitHandle.WaitOne($pendingEveryMs)) {
            Sync-Pending $pendingUrl $config.ExpectedAuth $state
        }
        $context = $listener.EndGetContext($wait)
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
