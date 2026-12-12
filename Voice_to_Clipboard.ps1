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
    if ($null -ne $json.message) { $text = $json.message } else { $text = $json.text }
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

# Один mutex для истории, границы и записи в буфер: ярлык запускает отдельный процесс.
function Invoke-HistoryLock([string]$Path, [scriptblock]$Action) {
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $key = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes([IO.Path]::GetFullPath($Path).ToLowerInvariant()))) }
    finally { $hash.Dispose() }
    $mutex = New-Object Threading.Mutex($false, "Local\VoiceHistory-$key")
    $held = $false
    try {
        try { $held = $mutex.WaitOne(2000) }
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
    $read = 0
    $keep = @($Items | Sort-Object { [long]$_.seq } -Descending |
        Where-Object { if ($_.unread) { $true } else { $read++; $read -le $Max } })
    Write-LocalFile $Path (ConvertTo-Json @{ items = $keep } -Depth 3)
}

function Add-History([string]$Path, [object[]]$Items, [int]$Max) {
    Invoke-HistoryLock $Path {
        # Прежняя запись сохраняет признаки непрочтения и применения при повторном POST/импорте.
        $seen = New-Object 'System.Collections.Generic.HashSet[string]'
        $merged = @(@(Read-History $Path -Strict) + $Items |
            Where-Object { -not $_.id -or $seen.Add([string]$_.id) })
        Save-History $Path $merged $Max
    }
}

function Get-SavedSeq([string]$Path, [object[]]$Items) {
    $last = [long]0
    if ([IO.File]::Exists("$Path.seq")) {
        $last = [long][IO.File]::ReadAllText("$Path.seq")
        if ($last -lt 0) { throw 'Invalid persisted seq' }
    }
    # У старых записей происхождения нет; прежний слушатель сохранял серверный номер в .seq.
    foreach ($item in $Items) {
        if ($item.applied -and [long]$item.serverSeq -gt $last) { $last = [long]$item.serverSeq }
    }
    $last
}

function New-ListenerState([string]$Path, [int]$Max) {
    @{ LastSeq = Get-SavedSeq $Path @(Read-History $Path); HistoryPath = $Path; HistoryMax = $Max }
}

function Save-LastSeq([hashtable]$State, [long]$Seq) {
    $State.LastSeq = [Math]::Max([long]$State.LastSeq, $Seq)
    Write-LocalFile "$($State.HistoryPath).seq" ([string]$State.LastSeq)
}

function Test-Quiet([string]$Path) {
    if (-not [IO.File]::Exists("$Path.quiet")) { return $false }
    $until = [long][IO.File]::ReadAllText("$Path.quiet")
    $until -gt [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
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
    $result = @{ ok = $false; applied = $false }
    try {
        Invoke-HistoryLock $State.HistoryPath {
            $items = @(Read-History $State.HistoryPath -Strict)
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
                    Write-Host "Устаревшая диктовка seq=$seq (последняя $($State.LastSeq)): сохранена в истории" -ForegroundColor Yellow
                    $null = Show-ToastSafe 'Устаревшая диктовка — буфер не изменён' $text
                }
            } else {
                Set-ClipboardText $text
                $result.applied = $true
                $entry.applied = $true
                # Обе записи полезны при сбое: .seq хранит границу после вытеснения из истории.
                try {
                    if ($null -ne $seq) { Save-LastSeq $State $seq }
                } finally {
                    Save-History $State.HistoryPath ($items + $entry) $State.HistoryMax
                }
                $result.toast = Show-ToastSafe 'В буфере обмена:' $text
            }
            $result.ok = $true
        }
    } catch {
        Write-Host "Диктовка не подтверждена: $($_.Exception.Message)" -ForegroundColor Red
        $result.error = $_.Exception.Message
        return @{ Status = 503; Body = $result }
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
    try {
        Invoke-HistoryLock $State.HistoryPath {
            $previous = @(Read-History $State.HistoryPath -Strict)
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
                } catch { Write-Host "Применение диктовки: $($_.Exception.Message)" -ForegroundColor Red }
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
    } catch { Write-Host "Очередь не записана: $($_.Exception.Message)" -ForegroundColor Yellow; return }
    try { Confirm-Pending $Url $Auth @($all | ForEach-Object { [string]$_.id }) }
    catch { Write-Host "Очередь не подтверждена, сервис отдаст её снова: $($_.Exception.Message)" -ForegroundColor Yellow }
}

function Set-SavedApplied([hashtable]$State, [string]$Id, [long]$Seq) {
    try { Save-LastSeq $State $Seq }
    finally {
        $items = @(Read-History $State.HistoryPath -Strict)
        $entry = $items | Where-Object { $_.id -ceq $Id } | Select-Object -First 1
        if ($entry) {
            $entry | Add-Member -NotePropertyMembers @{ applied = $true; serverSeq = $Seq } -Force
            Save-History $State.HistoryPath $items $State.HistoryMax
        }
    }
}

function Show-HistoryWindow([string]$Path, [object[]]$Items) {
    Add-Type -AssemblyName System.Windows.Forms
    $form = New-Object Windows.Forms.Form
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
        $toolbar.WrapContents = $false
        $unread = New-Object Windows.Forms.CheckBox
        $unread.AutoSize = $true
        $unread.Text = 'Только непрочитанные'
        $quiet = New-Object Windows.Forms.CheckBox
        $quiet.AutoSize = $true
        $quiet.Text = 'Только в историю (на час)'
        $quiet.Checked = Test-Quiet $Path
        $quiet.Tag = $quiet.Checked
        $toolbar.Controls.AddRange(@($unread, $quiet))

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
        $actions.WrapContents = $false
        $copy = New-Object Windows.Forms.Button
        $copy.Text = 'Копировать в буфер'
        $copy.AutoSize = $true
        $read = New-Object Windows.Forms.Button
        $read.Text = 'Отметить прочитанным'
        $read.AutoSize = $true
        $cancel = New-Object Windows.Forms.Button
        $cancel.Text = 'Закрыть'
        $cancel.DialogResult = 'Cancel'
        $actions.Controls.AddRange(@($copy, $read, $cancel))
        $form.AcceptButton = $copy
        $form.CancelButton = $cancel

        $grid.add_SelectionChanged({
            $selected = $grid.SelectedRows.Count -gt 0
            $copy.Enabled = $selected
            $read.Enabled = $selected -and $grid.SelectedRows[0].Tag.unread
        })
        $refresh = {
            $grid.Rows.Clear()
            foreach ($item in $Items) {
                if ($unread.Checked -and -not $item.unread) { continue }
                $status = if ($item.unread) { 'Да' } else { '' }
                $index = $grid.Rows.Add($status, $item.received, $item.text)
                $grid.Rows[$index].Tag = $item
            }
            $grid.ClearSelection()
        }
        $unread.add_CheckedChanged({ & $refresh })
        $quiet.add_CheckedChanged({
            if ($quiet.Checked -eq $quiet.Tag) { return }
            try {
                Set-Quiet $Path $quiet.Checked
                $quiet.Tag = $quiet.Checked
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
        $read.add_Click({
            if ($grid.SelectedRows.Count -eq 0) { return }
            $form.Tag = @{ Action = 'read'; Item = $grid.SelectedRows[0].Tag }
            $form.Close()
        })
        $form.Controls.AddRange(@($grid, $actions, $toolbar))
        $copy.Enabled = $read.Enabled = $false
        & $refresh
        $null = $form.ShowDialog()
        $form.Tag
    } finally { $form.Dispose() }
}

function Invoke-Restore([string]$Path) {
    $rows = @(Read-History $Path)
    $selection = Show-HistoryWindow $Path $rows
    if (-not $selection) { return }
    $copy = $selection.Action -eq 'copy'
    $pick = $selection.Item
    Invoke-HistoryLock $Path {
        $items = @(Read-History $Path -Strict)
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
                try { Save-LastSeq $state ([long]$seq) }
                catch { Write-Host "Граница не записана: $($_.Exception.Message)" -ForegroundColor Yellow }
            }
            if ($item) { $item | Add-Member -NotePropertyMembers @{ applied = $true; serverSeq = $seq } -Force }
        }
        if ($item) {
            $item | Add-Member -NotePropertyName unread -NotePropertyValue $false -Force
            try { Save-History $Path $items $historyMax }
            catch {
                if (-not $copy) { throw }
                Write-Host "История не записана: $($_.Exception.Message)" -ForegroundColor Yellow
            }
        }
    }
    if ($copy) { $null = Show-ToastSafe 'В буфере обмена:' $pick.text }
}

function Invoke-ListenerLoop($Listener, [hashtable]$Config, [hashtable]$State, [string]$Url,
                             [int]$PollEveryMs, $Clock = [Diagnostics.Stopwatch]::StartNew()) {
    $nextPoll = $Clock.ElapsedMilliseconds + $PollEveryMs
    while ($Listener.IsListening) {
        $context = $null
        try {
            $wait = $Listener.BeginGetContext($null, $null)
            try {
                while ($true) {
                    $left = $nextPoll - $Clock.ElapsedMilliseconds
                    if ($left -le 0) {
                        Sync-Pending $Url $Config.ExpectedAuth $State
                        $nextPoll = $Clock.ElapsedMilliseconds + $PollEveryMs
                    } elseif ($wait.AsyncWaitHandle.WaitOne([int]$left)) { break }
                }
                $context = $Listener.EndGetContext($wait)
            } finally { $wait.AsyncWaitHandle.Close() }
            Invoke-Request $context.Request $context.Response $Config $State
        } catch {
            if (-not $Listener.IsListening) { break }
            Write-Host "Ошибка в цикле: $($_.Exception.Message)" -ForegroundColor Red
            if ($context) { try { $context.Response.Abort() } catch { } }
        }
    }
}

if ($dotSourced) { return }

$script:useBurntToast = Initialize-Toast
if ($Restore) {
    try { Invoke-Restore $historyPath }
    catch {
        $null = Show-ToastSafe 'Действие с историей не выполнено' $_.Exception.Message
        exit 1
    }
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

Invoke-ListenerLoop $listener $config $state $pendingUrl $pendingEveryMs

$listener.Stop()
Write-Host "Clipboard server stopped."
