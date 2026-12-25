# Приёмник буфера обмена на work: POST {"message": "...", "seq": N, "id": "..."} от debian-сервиса
# voice_to_clipboard → Set-Clipboard + toast. Ответ — JSON {ok, applied, ...}: по нему сервис
# отличает запись в буфер от отказа и от устаревшей диктовки.
# -Restore — не слушатель, а выбор одной из последних диктовок обратно в буфер (ярлык «Вернуть
# диктовку» в меню «Пуск», его ставит Voice_to_Clipboard_task.ps1).
# Тесты (tests/Voice_to_Clipboard.Tests.ps1) dot-source'ят файл ради функций: тогда слушатель
# не запускается.
param([switch]$Restore, [switch]$SetToken, [switch]$Pull,
      [string]$ListenHost = '127.0.0.1')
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

$logPath = Join-Path (Split-Path -Parent $historyPath) 'listener.log'
$script:corruptNotice = $false
$script:toastId = 'VoiceToClipboard'
$script:pendingClient = $null
Add-Type -AssemblyName System.Net.Http

function Write-Log([string]$Message) {
    try {
        $null = [IO.Directory]::CreateDirectory((Split-Path -Parent $logPath))
        if ([IO.File]::Exists($logPath) -and ([IO.FileInfo]$logPath).Length -gt 256KB) {
            Move-Item -LiteralPath $logPath -Destination "$logPath.1" -Force -ErrorAction Stop
        }
        [IO.File]::AppendAllText($logPath, ((Get-Date).ToString('s') + " $Message" + [Environment]::NewLine))
    } catch { Write-Warning 'Не удалось записать listener.log' }
}

function Move-Corrupt([string]$Path) {
    [IO.File]::Move($Path, "$Path.corrupt.$([DateTime]::UtcNow.Ticks)")
    Write-Log "Повреждён файл $([IO.Path]::GetFileName($Path)), сохранена копия."
    $script:corruptNotice = $true
}

function Show-CorruptNotice {
    if ($script:corruptNotice) {
        $script:corruptNotice = $false
        $null = Show-ToastSafe 'Восстановление истории' 'Повреждённый файл сохранён с пометкой corrupt. См. listener.log.'
    }
}

function Escape-XmlText([string]$s) {
    if ($s.Length -gt 250) { $s = $s.Substring(0, 249) + '…' }
    $s = $s -replace '[\x00-\x08\x0B\x0C\x0E-\x1F\uFFFE\uFFFF]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]', ''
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
function Test-ServerSeq($Seq) {
    ($Seq -is [int] -or $Seq -is [long]) -and $Seq -gt 0 -and $Seq -lt 4102444800000000L
}

function Get-Dictation([string]$ContentType, [byte[]]$Bytes, [switch]$AllowLegacy) {
    try { $body = [Text.UTF8Encoding]::new($false, $true).GetString($Bytes) }
    catch { return @{ Status = 400; Error = 'invalid UTF-8' } }
    if (-not $body.Trim()) { return @{ Status = 400; Error = 'empty body' } }
    $type = $ContentType.Split(';')[0].Trim().ToLowerInvariant()
    if ($AllowLegacy -and $type -eq 'text/plain') { return @{ Status = 200; Text = $body; Seq = $null; Id = $null } }
    if ($type -ne 'application/json') { return @{ Status = 415; Error = "unsupported content-type '$type'" } }
    try { $json = $body | ConvertFrom-Json } catch { return @{ Status = 400; Error = 'bad json' } }
    if ($json -isnot [System.Management.Automation.PSCustomObject]) { return @{ Status = 400; Error = 'json object expected' } }
    if ($null -ne $json.message) { $text = $json.message } else { $text = $json.text }
    if ($text -isnot [string] -or -not $text.Trim()) { return @{ Status = 400; Error = "'message' must be a non-empty string" } }
    $seq = $json.seq
    if (-not (Test-ServerSeq $seq) -and -not ($AllowLegacy -and $null -eq $seq)) {
        return @{ Status = 400; Error = 'invalid seq' }
    }
    @{ Status = 200; Text = $text; Seq = $seq; Id = [string]$json.id }
}

function Read-History([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -ErrorAction Stop)) { return }
    $raw = [IO.File]::ReadAllText($Path, [Text.Encoding]::UTF8)
    try {
        $json = ConvertFrom-Json -InputObject $raw -ErrorAction Stop
        if ($json.items -isnot [array]) { throw 'invalid history' }
        $items = @($json.items | Where-Object { $null -ne $_ -and $_.text -is [string] -and $_.text.Trim() })
        foreach ($item in $items) {
            if ($null -ne $item.serverSeq -and -not (Test-ServerSeq $item.serverSeq)) { throw 'invalid seq' }
            $null = [long]$item.seq
        }
        $items
    } catch { Move-Corrupt $Path }
}

function Read-Counter([string]$Path, [long]$Limit) {
    if (-not (Test-Path -LiteralPath $Path -ErrorAction Stop)) { return 0L }
    $raw = [IO.File]::ReadAllText($Path)
    $value = 0L
    if ($raw -notmatch '^[0-9]+$' -or -not [long]::TryParse($raw, [ref]$value) -or $value -ge $Limit) {
        Move-Corrupt $Path
        return 0L
    }
    $value
}

function Write-LocalFile([string]$Path, [string]$Text) {
    $dir = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force -ErrorAction Stop | Out-Null }
    try {
        $tmp = "$Path.$([guid]::NewGuid()).tmp"
        $bytes = [Text.Encoding]::UTF8.GetBytes($Text)
        for ($attempt = 1; ; $attempt++) {
            try {
                $fs = [IO.File]::Open($tmp, 'Create', 'Write', 'None')
                try { $fs.Write($bytes, 0, $bytes.Length); $fs.Flush($true) } finally { $fs.Dispose() }
                if ([IO.File]::Exists($Path)) { [IO.File]::Replace($tmp, $Path, [NullString]::Value) }
                else { [IO.File]::Move($tmp, $Path) }
                break
            } catch [IO.IOException], [UnauthorizedAccessException] {
                # Windows can briefly refuse replacement (sharing violation / error 1175).
                # Recreate the temporary file on retry; a persistent failure still propagates.
                if ($attempt -ge 3) { throw }
                Start-Sleep -Milliseconds 50
            }
        }
    } finally {
        if ([IO.File]::Exists($tmp)) { Remove-Item -LiteralPath $tmp -ErrorAction SilentlyContinue }
    }
}

# Один mutex для истории, границы и записи в буфер: ярлык запускает отдельный процесс.
function Invoke-HistoryLock([string]$Path, [scriptblock]$Action) {
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $key = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes([IO.Path]::GetFullPath($Path).ToLowerInvariant()))) }
    finally { $hash.Dispose() }
    $mutex = New-Object Threading.Mutex($false, "Local\VoiceHistory-$key")
    $held = $false
    try {
        try { $held = $mutex.WaitOne(6000) }
        catch [Threading.AbandonedMutexException] { $held = $true }
        if (-not $held) { throw 'History is busy' }
        & $Action
    } finally {
        if ($held) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

# Не больше $Max прочитанных; непрочитанные сохраняются до явного выбора пользователя.
function Save-History([string]$Path, [object[]]$Items, [int]$Max) {
    if (@($Items | Where-Object { $_.unread }).Count -gt 2000) {
        throw 'Слишком много непрочитанных записей. Откройте «Вернуть диктовку».'
    }
    $read = 0
    $keep = @($Items | Sort-Object { [long]$_.seq } -Descending |
        Where-Object { if ($_.unread) { $true } else { $read++; $read -le $Max } })
    Write-LocalFile $Path (ConvertTo-Json @{ items = $keep } -Depth 3)
}

function Add-History([string]$Path, [object[]]$Items, [int]$Max) {
    Invoke-HistoryLock $Path {
        # Прежняя запись сохраняет признаки непрочтения и применения при повторном POST/импорте.
        $seen = New-Object 'System.Collections.Generic.HashSet[string]'
        $merged = @(@(Read-History $Path) + $Items |
            Where-Object { -not $_.id -or $seen.Add([string]$_.id) })
        Save-History $Path $merged $Max
    }
}

function Get-SavedSeq([string]$Path, [object[]]$Items) {
    $last = Read-Counter "$Path.seq" 4102444800000000L
    # У старых записей происхождения нет; прежний слушатель сохранял серверный номер в .seq.
    foreach ($item in $Items) {
        if ($item.applied -and [long]$item.serverSeq -gt $last) { $last = [long]$item.serverSeq }
    }
    $last
}

function New-ListenerState([string]$Path, [int]$Max) {
    Invoke-HistoryLock $Path {
        @{ LastSeq = Get-SavedSeq $Path @(Read-History $Path); HistoryPath = $Path; HistoryMax = $Max }
    }
}

function Save-LastSeq([hashtable]$State, [long]$Seq) {
    $last = [Math]::Max([long]$State.LastSeq, $Seq)
    Write-LocalFile "$($State.HistoryPath).seq" ([string]$last)
    $State.LastSeq = $last
}

function Save-AppliedSeq($State, $Seq) {
    if ($null -eq $Seq) { return }
    try { Save-LastSeq $State $Seq } catch { Write-Log 'Не удалось записать .seq, граница сохранена в истории' }
}

function Test-Quiet([string]$Path) {
    (Read-Counter "$Path.quiet" 4102444800L) -gt [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
}

function Set-Quiet([string]$Path, [bool]$Enabled) {
    Invoke-HistoryLock $Path {
        $until = if ($Enabled) { [DateTimeOffset]::UtcNow.AddHours(1).ToUnixTimeSeconds() } else { 0 }
        Write-LocalFile "$Path.quiet" ([string]$until)
    }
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
        $appKey = 'HKCU:\Software\Classes\AppUserModelId\VoiceToClipboard'
        if (-not (Test-Path -LiteralPath $appKey)) {
            $null = New-Item -Path $appKey -Force -ErrorAction Stop
        }
        Set-ItemProperty -LiteralPath $appKey -Name DisplayName -Value 'Voice to Clipboard' -ErrorAction Stop
    } catch {
        $script:toastId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
        Write-Log 'Не удалось зарегистрировать идентификатор уведомлений'
    }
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
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($script:toastId).Show($toast)
}

# Уведомление — только сообщение пользователю: его сбой журналируется и не трогает буфер.
function Show-ToastSafe([string]$Title, [string]$Text) {
    try { Show-Toast $Title $Text; $true }
    catch { Write-Log 'Не удалось показать уведомление'; $false }
}

# $State.LastSeq — seq последней записанной диктовки. Поздно доставленная более ранняя (seq
# меньше) буфер не трогает: иначе медленная старая диктовка затёрла бы свежую.
function Invoke-Dictation([hashtable]$Dictation, [hashtable]$State) {
    $result = @{ ok = $false; applied = $false }
    try {
        Invoke-HistoryLock $State.HistoryPath {
            $items = @(Read-History $State.HistoryPath)
            $existing = $items | Where-Object { $Dictation.Id -and $_.id -ceq $Dictation.Id } | Select-Object -First 1
            if ($existing) {
                $result.applied = [bool]$existing.applied
                if (-not $result.applied) {
                    $result.reason = if ($existing.reason) { $existing.reason } else { 'history' }
                }
                $result.ok = $true
                return
            }
            $text = $Dictation.Text
            $seq = $Dictation.Seq
            $entry = @{ id = $Dictation.Id; received = (Get-Date).ToString('s'); text = $text; serverSeq = $seq
                        seq = $(if ($null -ne $seq) { $seq } else { [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() * 1000 }) }
            $State.LastSeq = [Math]::Max([long]$State.LastSeq, (Get-SavedSeq $State.HistoryPath $items))
            $quiet = Test-Quiet $State.HistoryPath
            if ($quiet -or ($null -ne $seq -and $seq -le $State.LastSeq)) {
                $entry.unread = $true
                $entry.reason = if ($quiet) { 'history' } else { 'stale' }
                Save-History $State.HistoryPath ($items + $entry) $State.HistoryMax
                $result.reason = $entry.reason
                if (-not $quiet) {
                    $result.title = 'Устаревшая диктовка — буфер не изменён'
                }
            } else {
                Set-ClipboardText $text
                $result.applied = $true
                $entry.applied = $true
                Save-History $State.HistoryPath ($items + $entry) $State.HistoryMax
                Save-AppliedSeq $State $seq
                $result.title = 'В буфере обмена:'
            }
            $result.ok = $true
        }
    } catch {
        Write-Log "Диктовка не подтверждена ($($_.Exception.GetType().Name))"
        $result.error = 'clipboard or history unavailable'
        return @{ Status = 503; Body = $result }
    }
    if ($result.title) {
        $result.toast = Show-ToastSafe $result.title $Dictation.Text
        $result.Remove('title')
    }
    @{ Status = 200; Body = $result }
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
        Write-Log '401 unauthorized'
        Send-Json $Response 401 @{ ok = $false; error = 'unauthorized' }
        return
    }
    $read = Read-Body $Request $Config.MaxBytes $Config.TimeoutMs
    if ($read.Status -eq 408) {
        Write-Log '408 timeout'
        $Response.Abort()
        return
    }
    if ($read.Status -eq 413) {
        Write-Log '413 request too large'
        Send-Json $Response 413 @{ ok = $false; error = 'payload too large' }
        return
    }
    $dictation = Get-Dictation $Request.ContentType $read.Bytes -AllowLegacy:([bool]$Config.AllowLegacy)
    if ($dictation.Status -ne 200) {
        Write-Log "Некорректная диктовка $($dictation.Status)"
        Send-Json $Response $dictation.Status @{ ok = $false; error = $dictation.Error }
        return
    }
    $result = Invoke-Dictation $dictation $State
    Send-Json $Response $result.Status $result.Body
}

function Assert-PendingUrl([string]$Url) {
    $uri = [Uri]$Url
    if (-not $uri.IsAbsoluteUri -or $uri.UserInfo -or $uri.Fragment -or $uri.Query -or
        ($uri.Scheme -ne 'https' -and -not ($uri.Scheme -eq 'http' -and $uri.IsLoopback))) {
        throw 'VTC_PENDING_URL должен использовать HTTPS или локальный HTTP без параметров'
    }
}

function Start-PendingRequest([string]$Url, [string]$Auth, [string]$Method, [bool]$Quiet) {
    if (-not $script:pendingClient) {
        if ([Net.ServicePointManager]::SecurityProtocol -ne [Net.SecurityProtocolType]::SystemDefault) {
            [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        }
        $handler = [Net.Http.HttpClientHandler]::new()
        $handler.AllowAutoRedirect = $false
        $handler.UseCookies = $false
        $script:pendingClient = [Net.Http.HttpClient]::new($handler)
        $script:pendingClient.Timeout = [TimeSpan]::FromSeconds(5)
        $script:pendingClient.MaxResponseContentBufferSize = 32MB
    }
    $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($Method), $Url)
    if ($Auth) { $request.Headers.Add('Authorization', $Auth) }
    $request.Headers.Add('X-VTC-Quiet', [string][int]$Quiet)
    @{ Request = $request; Task = $script:pendingClient.SendAsync($request); Method = $Method }
}

function Receive-PendingResponse($Operation) {
    try {
        $response = $Operation.Task.GetAwaiter().GetResult()
        $null = $response.EnsureSuccessStatusCode()
        if ($Operation.Method -eq 'GET') {
            $bytes = $response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
            return [Text.UTF8Encoding]::new($false, $true).GetString($bytes)
        }
    } finally {
        if ($response) { $response.Dispose() }
        $Operation.Request.Dispose()
    }
}

function Get-Pending([string]$Url, [string]$Auth, $Operation) {
    Assert-PendingUrl $Url
    if (-not $Operation) { $Operation = Start-PendingRequest $Url $Auth GET }
    $json = ConvertFrom-Json -InputObject (Receive-PendingResponse $Operation) -ErrorAction Stop
    if (-not $json.PSObject.Properties['items'] -or $json.items -isnot [array]) { throw 'invalid pending response' }
    foreach ($item in $json.items) {
        if ($item.id -is [string] -and $item.id -cmatch '^[a-f0-9]{12}$' -and
            $item.text -is [string] -and $item.text.Trim() -and (Test-ServerSeq $item.seq) -and
            ($item.age_s -is [int] -or $item.age_s -is [long]) -and $item.age_s -ge 0) { $item }
    }
}

function Confirm-Pending([string]$Url, [string]$Auth, [string[]]$Ids, $Queue) {
    Assert-PendingUrl $Url
    for ($i = 0; $i -lt $Ids.Count; $i += 50) {
        $end = [Math]::Min($i + 49, $Ids.Count - 1)
        $batch = $Ids[$i..$end] | ForEach-Object { [Uri]::EscapeDataString($_) }
        $address = "{0}?ids={1}" -f $Url, ($batch -join ',')
        if ($null -ne $Queue) { $Queue.Enqueue($address) }
        else { Receive-PendingResponse (Start-PendingRequest $address $Auth DELETE) }
    }
}

# Диктовки, не дошедшие до буфера, пока слушатель не работал (work выключен, пользователь не
# вошёл), — в историю. С -AutoApply (только при старте) самая свежая из них идёт и в буфер, если
# она моложе $MaxAgeS и новее последней записанной; остальное достаёт «Вернуть диктовку».
# Записанное в историю подтверждается сервису; без подтверждения он отдаст его снова.
function Sync-Pending([string]$Url, [string]$Auth, [hashtable]$State, [switch]$AutoApply, [int]$MaxAgeS = 600,
                      $Operation, $Queue) {
    if (-not $Url) { return }
    $notice = @{}
    try { $all = @(Get-Pending $Url $Auth $Operation) }
    catch {
        Write-Log "Очередь недоступна ($($_.Exception.GetType().Name))"
        if ($Operation) { throw }
        return
    }
    if ($all.Count -eq 0) { return }
    # Уже записанные в историю (прежнее подтверждение не дошло, или диктовка дошла напрямую, а
    # потерялся ответ слушателя) только подтверждаются — без буфера и уведомления.
    try {
        Invoke-HistoryLock $State.HistoryPath {
            $previous = @(Read-History $State.HistoryPath)
            $known = @($previous | ForEach-Object { [string]$_.id })
            $items = @($all | Where-Object { $known -cnotcontains [string]$_.id })
            if ($items.Count -eq 0) { return }
            $now = Get-Date
            Add-History $State.HistoryPath @($items | ForEach-Object {
                @{ id = $_.id; seq = [long]$_.seq; serverSeq = [long]$_.seq; reason = 'history'
                   received = $now.AddSeconds(-[double]$_.age_s).ToString('s'); text = $_.text; unread = $true }
            }) $State.HistoryMax
            if (Test-Quiet $State.HistoryPath) { return }

            $newest = $items | Sort-Object { [long]$_.seq } | Select-Object -Last 1
            $applied = $false
            $State.LastSeq = [Math]::Max([long]$State.LastSeq, (Get-SavedSeq $State.HistoryPath $previous))
            if ($AutoApply -and [double]$newest.age_s -le $MaxAgeS -and [long]$newest.seq -gt $State.LastSeq) {
                try {
                    Set-ClipboardText $newest.text
                    $applied = $true
                    Set-SavedApplied $State $newest.id ([long]$newest.seq)
                } catch { Write-Log 'Не удалось применить запись из очереди' }
            }
            Write-Log "Из очереди получено $($items.Count), в буфер $applied"
            $rest = $items.Count - [int]$applied
            if ($applied) {
                $notice.Title = 'В буфере — диктовка, пришедшая без вас'
                if ($rest) { $notice.Title += " (ещё $rest — «Вернуть диктовку»)" }
                $notice.Text = $newest.text
            } else {
                $notice.Title = "Не дошли до буфера: $rest"
                $notice.Text = 'Взять в буфер — ярлык «Вернуть диктовку» в меню «Пуск»'
            }
        }
    } catch { Write-Log 'Ошибка сохранения очереди. Проверьте диск и число непрочитанных записей'; return }
    if ($notice.Title) { $null = Show-ToastSafe $notice.Title $notice.Text }
    try { Confirm-Pending $Url $Auth @($all | ForEach-Object { [string]$_.id }) $Queue }
    catch { Write-Log 'Очередь не подтверждена, сервис отдаст её снова' }
}

function Set-SavedApplied([hashtable]$State, [string]$Id, [long]$Seq) {
    $items = @(Read-History $State.HistoryPath)
    $entry = $items | Where-Object { $_.id -ceq $Id } | Select-Object -First 1
    if ($entry) {
        $entry | Add-Member -NotePropertyMembers @{ applied = $true; serverSeq = $Seq; unread = $false } -Force
        $entry.PSObject.Properties.Remove('reason')
        Save-History $State.HistoryPath $items $State.HistoryMax
        Save-AppliedSeq $State $Seq
    }
}

function Set-ReadItems([string]$Path, [object[]]$Selected, [int]$Max) {
    $ids = @($Selected | ForEach-Object { "$($_.id)/$($_.seq)" })
    Invoke-HistoryLock $Path {
        $items = @(Read-History $Path)
        foreach ($item in $items) {
            if ($item.unread -and $ids -ccontains "$($item.id)/$($item.seq)") { $item.unread = $false }
        }
        Save-History $Path $items $Max
    }
}

function Show-HistoryWindow([string]$Path, [object[]]$Items, [int]$Max) {
    Add-Type -AssemblyName System.Windows.Forms
    [Windows.Forms.Application]::EnableVisualStyles()
    $form = New-Object Windows.Forms.Form
    $form.SuspendLayout()
    $form.AutoScaleDimensions = [Drawing.SizeF]::new(96, 96)
    try {
        $form.Text = 'Вернуть диктовку'
        $form.StartPosition = 'CenterScreen'
        $form.ClientSize = [Drawing.Size]::new(780, 430)
        $form.MinimumSize = [Drawing.Size]::new(600, 300)
        $form.AutoScaleMode = 'Dpi'
        $toolbar = New-Object Windows.Forms.FlowLayoutPanel
        $toolbar.Dock = 'Top'
        $toolbar.AutoSize = $true
        $toolbar.Padding = [Windows.Forms.Padding]::new(8)
        $toolbar.WrapContents = $true
        $unread = New-Object Windows.Forms.CheckBox
        $unread.AutoSize = $true
        $unread.Text = 'Только непрочитанные'
        $quiet = New-Object Windows.Forms.CheckBox
        $quiet.AutoSize = $true
        $showQuiet = {
            $until = Invoke-HistoryLock $Path { Read-Counter "$Path.quiet" 4102444800L }
            $quiet.Tag = $until -gt [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
            $quiet.Checked = $quiet.Tag
            $quiet.Text = if ($quiet.Checked) {
                'Только в историю (до ' + [DateTimeOffset]::FromUnixTimeSeconds($until).ToLocalTime().ToString('HH:mm') + ')'
            } else { 'Только в историю (на час)' }
        }
        & $showQuiet
        $search = New-Object Windows.Forms.TextBox
        $search.Width = 200
        $searchLabel = New-Object Windows.Forms.Label
        $searchLabel.Text = 'Поиск'
        $searchLabel.AutoSize = $true
        $toolbar.Controls.AddRange(@($unread, $quiet, $searchLabel, $search))

        $split = New-Object Windows.Forms.SplitContainer
        $split.Dock = 'Fill'
        $split.Orientation = 'Horizontal'
        $split.Size = $form.ClientSize
        $split.SplitterDistance = 250
        $preview = New-Object Windows.Forms.TextBox
        $preview.Dock = 'Fill'
        $preview.Multiline = $preview.ReadOnly = $true
        $preview.ScrollBars = 'Vertical'
        $split.Panel2.Controls.Add($preview)
        $grid = New-Object Windows.Forms.DataGridView
        $grid.Dock = 'Fill'
        $grid.ReadOnly = $true
        $grid.AllowUserToAddRows = $false
        $grid.AllowUserToDeleteRows = $false
        $grid.MultiSelect = $false
        $grid.SelectionMode = 'FullRowSelect'
        $grid.RowHeadersVisible = $false
        $null = $grid.Columns.Add('unread', 'Непрочитано')
        $null = $grid.Columns.Add('received', 'Время')
        $null = $grid.Columns.Add('text', 'Диктовка')
        $grid.Columns['unread'].Width = 100
        $grid.Columns['received'].Width = 150
        $grid.Columns['text'].AutoSizeMode = 'Fill'

        $actions = New-Object Windows.Forms.FlowLayoutPanel
        $actions.Dock = 'Bottom'
        $actions.AutoSize = $true
        $actions.Padding = [Windows.Forms.Padding]::new(8)
        $actions.WrapContents = $true
        $copy = New-Object Windows.Forms.Button
        $copy.Text = 'Копировать в буфер'
        $copy.AutoSize = $true
        $read = New-Object Windows.Forms.Button
        $read.Text = 'Отметить прочитанным'
        $read.AutoSize = $true
        $cancel = New-Object Windows.Forms.Button
        $cancel.Text = 'Закрыть'
        $cancel.DialogResult = 'Cancel'
        $allRead = New-Object Windows.Forms.Button
        $allRead.Text = 'Все прочитаны'
        $allRead.AutoSize = $true
        $actions.Controls.AddRange(@($copy, $read, $allRead, $cancel))
        $form.AcceptButton = $copy
        $form.CancelButton = $cancel

        $grid.add_SelectionChanged({
            $selected = $grid.SelectedRows.Count -gt 0
            $preview.Text = if ($selected) { $grid.SelectedRows[0].Tag.text -replace '\r?\n', [Environment]::NewLine } else { '' }
            $copy.Enabled = $selected
            $read.Enabled = $selected -and $grid.SelectedRows[0].Tag.unread
        })
        $refresh = {
            $grid.Rows.Clear()
            foreach ($item in $Items) {
                if ($unread.Checked -and -not $item.unread) { continue }
                if ($search.Text -and $item.text.IndexOf($search.Text, [StringComparison]::CurrentCultureIgnoreCase) -lt 0) { continue }
                $status = if ($item.unread) { 'Да' } else { '' }
                $index = $grid.Rows.Add($status, $item.received, $item.text)
                $grid.Rows[$index].Tag = $item
            }
            $grid.ClearSelection()
        }
        $search.add_TextChanged({ & $refresh })
        $unread.add_CheckedChanged({ & $refresh })
        $quiet.add_CheckedChanged({
            if ($quiet.Checked -eq $quiet.Tag) { return }
            try {
                Set-Quiet $Path $quiet.Checked
                & $showQuiet
            }
            catch {
                $quiet.Checked = $quiet.Tag
                $null = [Windows.Forms.MessageBox]::Show($form, $_.Exception.Message, 'Режим не сохранён')
            }
        })
        $copy.add_Click({
            if ($grid.SelectedRows.Count -eq 0) { return }
            $form.Tag = @{ Action = 'copy'; Item = $grid.SelectedRows[0].Tag }
            $form.Close()
        })
        $mark = {
            param($selected)
            try {
                Set-ReadItems $Path $selected $Max
                foreach ($entry in $selected) { $entry.unread = $false }
                & $refresh
            } catch { $null = [Windows.Forms.MessageBox]::Show($form, 'Не удалось сохранить историю') }
        }
        $read.add_Click({ if ($grid.SelectedRows.Count) { & $mark @($grid.SelectedRows[0].Tag) } })
        $allRead.add_Click({ & $mark @($Items | Where-Object { $_.unread }) })
        $grid.add_CellDoubleClick({ param($sender, $eventArgs)
            if ($eventArgs.RowIndex -ge 0) { $copy.PerformClick() }
        })
        $grid.add_KeyDown({ param($sender, $eventArgs)
            if ($eventArgs.KeyCode -eq 'Enter') { $eventArgs.SuppressKeyPress = $true; $copy.PerformClick() }
        })
        $split.Panel1.Controls.Add($grid)
        $form.Controls.AddRange(@($split, $actions, $toolbar))
        $form.ResumeLayout($true)
        $copy.Enabled = $read.Enabled = $false
        & $refresh
        $null = $form.ShowDialog()
        $form.Tag
    } finally { $form.Dispose() }
}

function Invoke-Restore([string]$Path, [int]$HistoryMax = 20) {
    $rows = @(Invoke-HistoryLock $Path { Read-History $Path })
    Show-CorruptNotice
    $selection = Show-HistoryWindow $Path $rows $HistoryMax
    if (-not $selection) { return }
    $copy = $selection.Action -eq 'copy'
    $pick = $selection.Item
    Invoke-HistoryLock $Path {
        $items = @(Read-History $Path)
        $item = $items | Where-Object {
            if ($pick.id) { $_.id -ceq $pick.id }
            else { -not $_.id -and $_.seq -eq $pick.seq -and $_.text -ceq $pick.text }
        } | Select-Object -First 1
        if ($copy) {
            Set-ClipboardText $pick.text
            # В старой истории unread применялся только для серверной очереди. Серверный
            # id позволяет узнать её и после явного снятия отметки старым слушателем.
            $seq = $pick.serverSeq
            if (-not $pick.PSObject.Properties['serverSeq'] -and ($pick.unread -or $pick.id -match '^[0-9a-f]{12}$')) {
                $seq = $pick.seq
            }
            if ($null -ne $seq) {
                $state = @{ HistoryPath = $Path; LastSeq = Get-SavedSeq $Path $items }
            }
            if ($item) { $item | Add-Member -NotePropertyMembers @{ applied = $true; serverSeq = $seq } -Force }
        }
        if ($item) {
            $item | Add-Member -NotePropertyName unread -NotePropertyValue $false -Force
            try { Save-History $Path $items $historyMax }
            catch {
                if (-not $copy) { throw }
                Write-Log 'История не записана'
            }
        }
        if ($copy -and $null -ne $seq) { Save-AppliedSeq $state $seq }
    }
    if ($copy) { $null = Show-ToastSafe 'В буфере обмена:' $pick.text }
}

function Invoke-ListenerLoop($Listener, [hashtable]$Config, [hashtable]$State, [string]$Url,
                             [int]$PollEveryMs, $Clock = [Diagnostics.Stopwatch]::StartNew(),
                             [int]$MaxAgeS = 600) {
    $nextPoll = 0L
    $retry = 0
    $startup = $true
    $queue = [Collections.Queue]::new()
    $operation = $null
    while ($Listener.IsListening) {
        $context = $null
        try {
            $wait = $Listener.BeginGetContext($null, $null)
            try {
                while ($true) {
                    $now = $Clock.ElapsedMilliseconds
                    if ($Config.Resume) {
                        foreach ($event in @(Get-Event -SourceIdentifier $Config.Resume -ErrorAction SilentlyContinue)) {
                            if ($event.SourceEventArgs.Mode -eq 'Resume') { $nextPoll = $now }
                            Remove-Event -EventIdentifier $event.EventIdentifier
                        }
                    }
                    try {
                        if ($operation -and $operation.Task.IsCompleted) {
                            if ($operation.Method -eq 'GET') {
                                Sync-Pending $Url $Config.PullAuth $State -AutoApply:($startup -and $now -lt $MaxAgeS * 1000) -MaxAgeS $MaxAgeS -Operation $operation -Queue $queue
                                $startup = $false
                            } else { Receive-PendingResponse $operation }
                            $operation = $null
                        }
                        if (-not $operation -and $queue.Count) {
                            $operation = Start-PendingRequest $queue.Dequeue() $Config.PullAuth DELETE
                        } elseif ($Url -and -not $operation -and $now -ge $nextPoll) {
                            $quiet = Invoke-HistoryLock $State.HistoryPath { Test-Quiet $State.HistoryPath }
                            $operation = Start-PendingRequest $Url $Config.PullAuth GET $quiet
                            $nextPoll = $now + $PollEveryMs
                        }
                    } catch {
                        Write-Log "Ошибка синхронизации ($($_.Exception.GetType().Name))"
                        $operation = $null
                        if ($startup -and $retry -lt 3) {
                            $nextPoll = $now + @(5000,15000,30000)[$retry]
                            $retry++
                        } else {
                            $startup = $false
                            $nextPoll = $now + $PollEveryMs
                        }
                    }
                    Show-CorruptNotice
                    $timeout = if ($operation) { 100 } elseif ($Url) { 1000 } else { $PollEveryMs }
                    if ($wait.AsyncWaitHandle.WaitOne($timeout)) { break }
                }
                $context = $Listener.EndGetContext($wait)
            } finally { $wait.AsyncWaitHandle.Close() }
            Invoke-Request $context.Request $context.Response $Config $State
        } catch {
            if (-not $Listener.IsListening) { break }
            Write-Log "Ошибка в цикле ($($_.Exception.GetType().Name))"
            if (-not $context) { throw }
            try { $context.Response.Abort() } catch { }
        }
    }
}

function Get-ListenerToken([string]$Path, [string]$Fallback) {
    if (-not [IO.File]::Exists($Path)) { return $Fallback }
    $secret = ConvertTo-SecureString ([IO.File]::ReadAllText($Path)) -ErrorAction Stop
    try { [Net.NetworkCredential]::new('', $secret).Password } finally { $secret.Dispose() }
}

if ($dotSourced) { return }

$ErrorActionPreference = 'Stop'
$tokenPath = Join-Path (Split-Path -Parent $historyPath) 'token.dpapi'
$pullPath = Join-Path (Split-Path -Parent $historyPath) 'pull.dpapi'
if ($SetToken) {
    if ($Pull) { $tokenPath = $pullPath }
    $secret = Read-Host 'Введите токен' -AsSecureString
    try {
        if (-not $secret.Length) { throw 'Пустой токен' }
        Write-LocalFile $tokenPath (ConvertFrom-SecureString $secret)
    } finally { $secret.Dispose() }
    exit 0
}

try {
    $script:useBurntToast = Initialize-Toast
    if ($Restore) {
        Invoke-Restore $historyPath $historyMax
        exit 0
    }

    $address = [Net.IPAddress]::Parse($ListenHost)
    if ($address.AddressFamily -ne 'InterNetwork' -or $address.Equals([Net.IPAddress]::Any)) {
        throw 'Укажите конкретный IPv4'
    }
    $local = [Net.IPAddress]::IsLoopback($address)
    $pushToken = Get-ListenerToken $tokenPath $env:CLIPBOARD_TOKEN
    $pullToken = Get-ListenerToken $pullPath $env:CLIPBOARD_PULL_TOKEN
    if (-not $pushToken -and (-not $local -or $env:CLIPBOARD_AUTH -ne 'off')) { throw 'CLIPBOARD_TOKEN не задан' }
    if (-not $pullToken) { $pullToken = $pushToken }
    if ($pendingUrl) { Assert-PendingUrl $pendingUrl }
    $config = @{
        ExpectedAuth = if ($pushToken) { "Bearer $pushToken" } else { $null }
        PullAuth = if ($pullToken) { "Bearer $pullToken" } else { $null }
        AllowLegacy = $local -and $env:VTC_ALLOW_LEGACY -eq 'on'
        MaxBytes = $maxBodyBytes
        TimeoutMs = $bodyTimeoutMs
    }
    $state = New-ListenerState $historyPath $historyMax
    $listener = [Net.HttpListener]::new()
    $listener.Prefixes.Add("http://$($address.IPAddressToString):$port/clipboard/")
    $listener.Start()
    Write-Log "Слушатель запущен на $ListenHost"
    if ($pendingUrl) {
        try {
            $null = Register-ObjectEvent -InputObject ([Microsoft.Win32.SystemEvents]) -EventName PowerModeChanged -SourceIdentifier 'VtcPower'
            $config.Resume = 'VtcPower'
        } catch { Write-Log 'События питания недоступны, остаётся периодическая проверка' }
    }
    Invoke-ListenerLoop $listener $config $state $pendingUrl $pendingEveryMs -MaxAgeS $autoApplyMaxAgeS
} catch {
    Write-Log "Остановка из-за ошибки ($($_.Exception.GetType().Name)), строка $($_.InvocationInfo.ScriptLineNumber)"
    $message = 'Проверьте настройки и listener.log в папке Voice_to_Clipboard.'
    if ($Restore) {
        Add-Type -AssemblyName System.Windows.Forms
        $null = [Windows.Forms.MessageBox]::Show($message, 'Не удалось открыть историю')
    } else {
        $null = Show-ToastSafe 'Слушатель не запущен' $message
    }
    exit 1
} finally {
    if ($config.Resume) { Unregister-Event -SourceIdentifier $config.Resume -ErrorAction SilentlyContinue }
    if ($listener) { $listener.Close() }
    if ($script:pendingClient) { $script:pendingClient.Dispose() }
}
