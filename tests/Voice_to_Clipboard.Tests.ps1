#Requires -Modules @{ ModuleName='Pester'; ModuleVersion='5.5' }
# Pester 5+ тесты Voice_to_Clipboard.ps1: файл dot-source'ится ради функций, слушатель не
# стартует. Буфер обмена и уведомления подменены в тестах.

BeforeAll {
    . (Join-Path $PSScriptRoot '..\Voice_to_Clipboard.ps1')

    $script:logPath = Join-Path $TestDrive 'listener.log'
    # Поток, чтение из которого не заканчивается, пока его не отпустят: медленный отправитель.
    if (-not ('StalledStream' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Threading;
public class StalledStream : Stream {
    public ManualResetEventSlim Release = new ManualResetEventSlim(false);
    public override int Read(byte[] buffer, int offset, int count) { Release.Wait(10000); return 0; }
    public override bool CanRead { get { return true; } }
    public override bool CanSeek { get { return false; } }
    public override bool CanWrite { get { return false; } }
    public override long Length { get { throw new NotSupportedException(); } }
    public override long Position { get { throw new NotSupportedException(); } set { throw new NotSupportedException(); } }
    public override void Flush() { }
    public override long Seek(long offset, SeekOrigin origin) { throw new NotSupportedException(); }
    public override void SetLength(long value) { throw new NotSupportedException(); }
    public override void Write(byte[] buffer, int offset, int count) { throw new NotSupportedException(); }
}
'@
    }

    function Get-Bytes([string]$s) { , [Text.Encoding]::UTF8.GetBytes($s) }

    # Запрос и ответ HttpListener: те свойства и методы, которыми пользуется Invoke-Request.
    function New-FakeRequest {
        param([string]$Method = 'POST', [string]$Body = '{"message":"текст","seq":10}',
              [string]$ContentType = 'application/json; charset=utf-8', [string]$Auth = 'Bearer AbCd',
              [IO.Stream]$Stream)
        $bytes = Get-Bytes $Body
        if (-not $Stream) { $Stream = New-Object IO.MemoryStream (, $bytes) }
        $headers = New-Object System.Collections.Specialized.NameValueCollection
        if ($Auth) { $headers.Add('Authorization', $Auth) }
        [pscustomobject]@{ HttpMethod = $Method; ContentType = $ContentType; ContentLength64 = $bytes.Length
                           Headers = $headers; InputStream = $Stream }
    }

    function New-FakeResponse {
        $r = [pscustomobject]@{ StatusCode = 200; ContentType = $null; ContentLength64 = 0
                                OutputStream = (New-Object IO.MemoryStream); Closed = $false; Aborted = $false }
        $r | Add-Member ScriptMethod Close { $this.Closed = $true }
        $r | Add-Member ScriptMethod Abort { $this.Aborted = $true }
        $r
    }

    function Get-ResponseJson($Response) {
        [Text.Encoding]::UTF8.GetString($Response.OutputStream.ToArray()) | ConvertFrom-Json
    }

    # Прогрев: в холодном процессе первые запись и чтение истории идут около секунды, и это
    # время иначе записалось бы на первый тест.
    $warm = Join-Path $TestDrive 'warm.json'
    Add-History $warm @(@{ id = 'w'; seq = 1; text = 'w' }) 1
    $null = Read-History $warm
}

Describe 'Test-Bearer' {
    It 'принимает точное совпадение' {
        Test-Bearer 'Bearer AbCd' 'Bearer AbCd' | Should -BeTrue
    }

    # Находка 2026-10-21: -ne сравнивал без учёта регистра и принимал «Bearer abcd».
    It 'отвергает: <name>' -TestCases @(
        @{ name = 'другой регистр токена'; header = 'Bearer abcd' }
        @{ name = 'нет заголовка'; header = $null }
        @{ name = 'короче'; header = 'Bearer AbC' }
        @{ name = 'длиннее'; header = 'Bearer AbCdE' }
    ) {
        Test-Bearer $header 'Bearer AbCd' | Should -BeFalse
    }
}

Describe 'Get-Dictation' {
    It 'JSON: текст и seq' {
        $d = Get-Dictation 'application/json; charset=utf-8' (Get-Bytes '{"message":"привет","seq":1792000000000000,"id":"x"}')
        $d.Status | Should -Be 200
        $d.Text | Should -Be 'привет'
        $d.Seq | Should -Be 1792000000000000
    }

    It 'JSON: поле text вместо message' {
        (Get-Dictation 'application/json' (Get-Bytes '{"text":"привет","seq":1}')).Text | Should -Be 'привет'
    }

    It 'text/plain — текст как есть' {
        $d = Get-Dictation 'text/plain; charset=utf-8' (Get-Bytes '{"message":"не JSON, а текст"}') -AllowLegacy
        $d.Text | Should -Be '{"message":"не JSON, а текст"}'
        $d.Seq | Should -BeNullOrEmpty
    }

    # Находка 2026-10-21: пустое тело, JSON без текста и неверные типы принимались с 200.
    It 'отвергает: <name>' -TestCases @(
        @{ name = 'пустое тело'; ctype = 'application/json'; body = ' '; status = 400 }
        @{ name = 'нет message'; ctype = 'application/json'; body = '{"foo":"x"}'; status = 400 }
        @{ name = 'message не строка'; ctype = 'application/json'; body = '{"message":5}'; status = 400 }
        @{ name = 'message — одноэлементный массив'; ctype = 'application/json'; body = '{"message":["hello"]}'; status = 400 }
        @{ name = 'text — одноэлементный массив'; ctype = 'application/json'; body = '{"text":["hello"]}'; status = 400 }
        @{ name = 'message пустой'; ctype = 'application/json'; body = '{"message":"  "}'; status = 400 }
        @{ name = 'массив'; ctype = 'application/json'; body = '["x"]'; status = 400 }
        @{ name = 'битый JSON'; ctype = 'application/json'; body = '{"message":'; status = 400 }
        @{ name = 'неверный seq'; ctype = 'application/json'; body = '{"message":"x","seq":9223372036854775807}'; status = 400 }
        @{ name = 'нет seq'; ctype = 'application/json'; body = '{"message":"x"}'; status = 400 }
        @{ name = 'plain без разрешения'; ctype = 'text/plain'; body = 'plain'; status = 415 }
        @{ name = 'seq строкой'; ctype = 'application/json'; body = '{"message":"x","seq":"1"}'; status = 400 }
        @{ name = 'чужой тип'; ctype = 'application/xml'; body = '<x/>'; status = 415 }
        @{ name = 'без типа'; ctype = ''; body = '{"message":"x"}'; status = 415 }
    ) {
        (Get-Dictation $ctype (Get-Bytes $body)).Status | Should -Be $status
    }
}

Describe 'Invoke-Dictation' {
    BeforeEach {
        $script:state = @{ LastSeq = [long]0; HistoryPath = (Join-Path $TestDrive "h-$([guid]::NewGuid()).json"); HistoryMax = 20 }
        $script:copied = [Collections.ArrayList]::new()
        Mock Start-Sleep { }
    }

    # Находка 2026-10-21: сбой toast попадал в catch «ошибки JSON», и буфер перезаписывался
    # всем телом запроса.
    It 'сбой toast не трогает уже записанный буфер' {
        Mock Set-Clipboard { [void]$script:copied.Add($Value) }
        Mock Show-Toast { throw 'toast broken' }
        $r = Invoke-Dictation @{ Text = 'диктовка'; Seq = 5 } $state
        $copied.ToArray() | Should -Be @('диктовка')
        $r.Status | Should -Be 200
        $r.Body.applied | Should -BeTrue
        $r.Body.toast | Should -BeFalse
    }

    # Находка 2026-10-21: non-terminating ошибка Set-Clipboard не ловилась, ответ был «OK».
    It 'занятый буфер — 503 после трёх попыток, seq не сдвигается' {
        Mock Set-Clipboard { Write-Error 'clipboard busy' }
        Mock Show-Toast { }
        $r = Invoke-Dictation @{ Text = 'x'; Seq = 5 } $state
        $r.Status | Should -Be 503
        $r.Body.error | Should -Be 'clipboard or history unavailable'
        Should -Invoke Set-Clipboard -Times 3 -Exactly
        $state.LastSeq | Should -Be 0
    }

    It 'буфер освободился со второй попытки' {
        $script:tries = 0
        Mock Set-Clipboard { $script:tries++; if ($script:tries -eq 1) { Write-Error 'busy' } }
        Mock Show-Toast { }
        (Invoke-Dictation @{ Text = 'x'; Seq = 5 } $state).Status | Should -Be 200
        $state.LastSeq | Should -Be 5
    }

    # Находка 2026-10-21: медленная ранняя диктовка перезаписывала более свежую.
    It 'ранняя диктовка не затирает более позднюю' {
        Mock Set-Clipboard { [void]$script:copied.Add($Value) }
        Mock Show-Toast { }
        $null = Invoke-Dictation @{ Text = 'новая'; Seq = 20 } $state
        $r = Invoke-Dictation @{ Text = 'старая'; Seq = 10 } $state
        $copied.ToArray() | Should -Be @('новая')
        $r.Status | Should -Be 200
        $r.Body.applied | Should -BeFalse
        $r.Body.reason | Should -Be 'stale'
    }

    It 'без seq — пишется всегда' {
        Mock Set-Clipboard { [void]$script:copied.Add($Value) }
        Mock Show-Toast { }
        $null = Invoke-Dictation @{ Text = 'с seq'; Seq = 20 } $state
        $null = Invoke-Dictation @{ Text = 'без seq'; Seq = $null } $state
        $copied.ToArray() | Should -Be @('с seq', 'без seq')
    }

    It 'записанная и устаревшая — в истории, отказ буфера — нет' {
        Mock Set-Clipboard { }
        Mock Show-Toast { }
        $null = Invoke-Dictation @{ Text = 'новая'; Seq = 20; Id = 'b' } $state
        $null = Invoke-Dictation @{ Text = 'старая'; Seq = 10; Id = 'a' } $state
        Mock Set-Clipboard { Write-Error 'busy' }
        $null = Invoke-Dictation @{ Text = 'не записана'; Seq = 30; Id = 'c' } $state
        @(Read-History $state.HistoryPath).text | Should -Be @('новая', 'старая')
    }

    It 'запоздалая диктовка сохраняется как непрочитанная даже при заполненной истории' {
        Mock Set-Clipboard { }
        Mock Show-Toast { }
        $state.HistoryMax = 1
        $null = Invoke-Dictation @{ Text = 'новая'; Seq = 20; Id = 'b' } $state
        (Invoke-Dictation @{ Text = 'старая'; Seq = 10; Id = 'a' } $state).Body.reason | Should -Be 'stale'
        $items = @(Read-History $state.HistoryPath)
        $items.id | Should -Be @('b', 'a')
        $items[1].unread | Should -BeTrue
        Mock Save-History { throw 'disk full' }
        $r = Invoke-Dictation @{ Text = 'ещё старше'; Seq = 5; Id = 'c' } $state
        $r.Status | Should -Be 503
        $r.Body.ok | Should -BeFalse
        Should -Invoke Set-Clipboard -Times 1 -Exactly
    }

    It 'повтор POST после потери ответа сохраняет applied и не копирует и не уведомляет снова' {
        Mock Set-Clipboard { }
        Mock Show-Toast { }
        $d = @{ Text = 'готово'; Seq = 20; Id = 'a' }
        $null = Invoke-Dictation $d $state
        (Invoke-Dictation $d $state).Body.applied | Should -BeTrue
        (Read-History $state.HistoryPath).applied | Should -BeTrue
        Should -Invoke Set-Clipboard -Times 1 -Exactly
        Should -Invoke Show-Toast -Times 1 -Exactly
    }

    It 'тихий режим подтверждает только сохранённый текст и не трогает буфер и уведомления' {
        Mock Set-Clipboard { }
        Mock Show-Toast { }
        Set-Quiet $state.HistoryPath $true
        $r = Invoke-Dictation @{ Text = 'тихо'; Seq = 20; Id = 'a' } $state
        $r.Status | Should -Be 200
        $r.Body.reason | Should -Be 'history'
        $r.Body.applied | Should -BeFalse
        (Read-History $state.HistoryPath).unread | Should -BeTrue
        Mock Save-History { throw 'disk full' }
        (Invoke-Dictation @{ Text = 'сбой'; Seq = 21; Id = 'b' } $state).Status | Should -Be 503
        Should -Invoke Set-Clipboard -Times 0
        Should -Invoke Show-Toast -Times 0
        Set-Quiet $state.HistoryPath $false
        Test-Quiet $state.HistoryPath | Should -BeFalse
    }
}

Describe 'Write-LocalFile' {
    BeforeEach { $script:path = Join-Path $TestDrive "write-$([guid]::NewGuid()).txt" }

    It 'повторяет атомарную замену, если файл освободился после первого отказа' {
        Write-LocalFile $path 'old'
        $script:locked = [IO.File]::Open($path, 'Open', 'Read', 'Read')
        Mock Start-Sleep { $script:locked.Dispose() }
        try {
            Write-LocalFile $path 'new'
            [IO.File]::ReadAllText($path) | Should -Be 'new'
            Should -Invoke Start-Sleep -Times 1 -Exactly
            Test-Path "$path.tmp" | Should -BeFalse
        } finally { $script:locked.Dispose() }
    }

    It 'длительная блокировка оставляет прежний файл и ошибку после трёх попыток' {
        Write-LocalFile $path 'old'
        $locked = [IO.File]::Open($path, 'Open', 'Read', 'Read')
        Mock Start-Sleep { }
        try {
            { Write-LocalFile $path 'new' } | Should -Throw
            [IO.File]::ReadAllText($path) | Should -Be 'old'
            Should -Invoke Start-Sleep -Times 2 -Exactly
            Test-Path "$path.tmp" | Should -BeFalse
        } finally { $locked.Dispose() }
    }
}

Describe 'Add-History' {
    BeforeEach { $script:path = (Join-Path $TestDrive "h-$([guid]::NewGuid()).json") }

    It 'свежие сверху, без повторов по id, не больше предела' {
        Add-History $path @(@{ id = 'a'; seq = 1; text = 'один' }, @{ id = 'b'; seq = 2; text = 'два' }) 2
        Add-History $path @(@{ id = 'b'; seq = 2; text = 'два' }, @{ id = 'c'; seq = 3; text = 'три' }) 2
        @(Read-History $path).text | Should -Be @('три', 'два')
        Test-Path "$path.tmp" | Should -BeFalse
    }

    It 'одна запись остаётся списком, кириллица — в UTF-8' {
        Add-History $path @(@{ id = 'a'; seq = 1; text = 'ёлка' }) 20
        $items = @(Read-History $path)
        $items.Count | Should -Be 1
        $items[0].text | Should -Be 'ёлка'
    }

    It 'ограничивает прочитанные, сохраняя все непрочитанные: Max=<max>' -TestCases @(
        @{ max = 2; expected = @('u7', 'r6', 'r5', 'u4', 'u1') }
        @{ max = 0; expected = @('u7', 'u4', 'u1') }
    ) {
        Add-History $path @(
            @{ id = 'r2'; seq = 2; text = 'read' }
            @{ id = 'u1'; seq = 1; text = 'unread'; unread = $true }
        ) $max
        Add-History $path @(
            @{ id = 'r3'; seq = 3; text = 'read' }
            @{ id = 'u4'; seq = 4; text = 'unread'; unread = $true }
            @{ id = 'r5'; seq = 5; text = 'read' }
            @{ id = 'r6'; seq = 6; text = 'read' }
            @{ id = 'u7'; seq = 7; text = 'unread'; unread = $true }
        ) $max
        @(Read-History $path).id | Should -Be $expected
    }

    It 'битый файл — пустая история, а не ошибка' {
        Set-Content -LiteralPath $path -Value '{не json'
        @(Read-History $path).Count | Should -Be 0
    }
}

# Идея 2026-10-21: диктовки, не дошедшие до буфера, пока work был выключен.
Describe 'Sync-Pending' {
    BeforeEach {
        $script:state = @{ LastSeq = [long]0; HistoryPath = (Join-Path $TestDrive "h-$([guid]::NewGuid()).json"); HistoryMax = 20 }
        $script:copied = [Collections.ArrayList]::new()
        Mock Set-Clipboard { [void]$script:copied.Add($Value) }
        Mock Show-Toast { }
        Mock Start-Sleep { }
        $script:pending = @(
            [pscustomobject]@{ id = 'a'; seq = 100; age_s = 3000; text = 'давняя' }
            [pscustomobject]@{ id = 'b'; seq = 200; age_s = 60; text = 'свежая' }
        )
        Mock Get-Pending { $script:pending }
        Mock Confirm-Pending { }
    }

    It 'пропускает запрос очереди, если адрес не настроен' {
        Sync-Pending '' 'Bearer x' $state -AutoApply
        Should -Invoke Get-Pending -Times 0 -Exactly
    }

    It 'при старте свежая — в буфер, все — в историю и подтверждены' {
        Sync-Pending 'u' 'Bearer x' $state -AutoApply -MaxAgeS 600
        $copied.ToArray() | Should -Be @('свежая')
        $state.LastSeq | Should -Be 200
        $first = @(Read-History $state.HistoryPath)[0]
        $first.unread | Should -BeFalse
        $first.reason | Should -BeNullOrEmpty
        @(Read-History $state.HistoryPath).text | Should -Be @('свежая', 'давняя')
        Should -Invoke Get-Pending -Times 1 -Exactly -ParameterFilter { $Auth -eq 'Bearer x' }
        Should -Invoke Confirm-Pending -Times 1 -Exactly -ParameterFilter { ($Ids -join ',') -eq 'a,b' -and $Auth -eq 'Bearer x' }
    }

    # Находка 2026-10-24: сервис помечал отданное сразу, и потерянный ответ терял диктовку.
    # Теперь он отдаёт её до подтверждения, а повтор уже записанного не трогает буфер.
    It 'уже записанные в историю — только подтверждаются' {
        Add-History $state.HistoryPath @(@{ id = 'a'; seq = 100; text = 'давняя' }, @{ id = 'b'; seq = 200; text = 'свежая' }) 20
        Sync-Pending 'u' $null $state -AutoApply -MaxAgeS 600
        $copied.Count | Should -Be 0
        Should -Invoke Show-Toast -Times 0
        Should -Invoke Confirm-Pending -Times 1 -Exactly -ParameterFilter { ($Ids -join ',') -eq 'a,b' }
    }

    It 'история не записана — не подтверждаются' {
        Mock Add-History { throw 'disk full' }
        Sync-Pending 'u' $null $state
        Should -Invoke Confirm-Pending -Times 0
    }

    It 'после сбоя DELETE заново подтверждает записанное, не повторяя копирование и уведомление' {
        Mock Confirm-Pending { throw 'request or response lost' }
        Sync-Pending 'u' $null $state -AutoApply
        Mock Confirm-Pending { }
        Sync-Pending 'u' $null $state -AutoApply
        Should -Invoke Confirm-Pending -Times 2 -Exactly
        $copied.ToArray() | Should -Be @('свежая')
        Should -Invoke Show-Toast -Times 1 -Exactly
    }

    It 'настоящая ошибка замены файла не подтверждает очередь' {
        Add-History $state.HistoryPath @(@{ id = 'old'; seq = 1; text = 'old' }) 20
        $locked = [IO.File]::Open($state.HistoryPath, 'Open', 'Read', 'Read')
        try {
            $ErrorActionPreference = 'Continue'
            Sync-Pending 'u' $null $state
            Should -Invoke Confirm-Pending -Times 0
            @(Read-History $state.HistoryPath).id | Should -Be @('old')
        } finally { $locked.Dispose() }
    }

    It 'весь импорт сверх лимита сохраняется даже при более свежей истории' {
        Add-History $state.HistoryPath @(@{ id = 'newer'; seq = 999; text = 'newer' }) 20
        $script:pending = @(1..25 | ForEach-Object {
            [pscustomobject]@{ id = "p$_"; seq = $_; age_s = 3000; text = "text $_" }
        })
        Sync-Pending 'u' $null $state
        $saved = @(Read-History $state.HistoryPath).id
        foreach ($item in $pending) { $saved | Should -Contain $item.id }
        Should -Invoke Confirm-Pending -Times 1 -Exactly -ParameterFilter { $Ids.Count -eq 25 }
    }

    It 'GET → досылка → DELETE → POST сохраняет непрочитанное сверх лимита' {
        $state.HistoryMax = 1
        Add-History $state.HistoryPath @(@{ id = 'new'; seq = 999; text = 'new' }) 1
        $script:pending = @([pscustomobject]@{ id = 'a'; seq = 100; age_s = 5; text = 'давняя' })
        Mock Confirm-Pending { @{ acked = @() } | Out-Null }
        Sync-Pending 'u' $null $state
        $reply = Invoke-Dictation @{ Id = 'a'; Seq = 100; Text = 'давняя' } $state
        $reply.Body.reason | Should -Be 'history'
        $items = @(Read-History $state.HistoryPath)
        $items.id | Should -Be @('new', 'a')
        $items[1].unread | Should -BeTrue
        Should -Invoke Set-Clipboard -Times 0
        Should -Invoke Show-Toast -Times 1 -Exactly
    }

    It 'при тихом режиме стартовый импорт не делает исключения для самой свежей' {
        Set-Quiet $state.HistoryPath $true
        Sync-Pending 'u' $null $state -AutoApply
        @(Read-History $state.HistoryPath).Count | Should -Be 2
        Should -Invoke Confirm-Pending -Times 1 -Exactly
        Should -Invoke Set-Clipboard -Times 0
        Should -Invoke Show-Toast -Times 0
    }

    It 'не применяет: <name>' -TestCases @(
        @{ name = 'без -AutoApply (периодический забор)'; auto = $false; maxAge = 600; last = 0 }
        @{ name = 'самая свежая старше предела'; auto = $true; maxAge = 30; last = 0 }
        @{ name = 'в буфере уже более поздняя'; auto = $true; maxAge = 600; last = 500 }
    ) {
        $state.LastSeq = [long]$last
        Sync-Pending 'u' $null $state -AutoApply:$auto -MaxAgeS $maxAge
        $copied.Count | Should -Be 0
        @(Read-History $state.HistoryPath).Count | Should -Be 2
        Should -Invoke Show-Toast -Times 1 -Exactly -ParameterFilter { $Title -like 'Не дошли до буфера: 2' }
    }

    It 'очередь пуста или недоступна — ничего' {
        $script:pending = @()
        Sync-Pending 'u' $null $state -AutoApply
        Mock Get-Pending { throw 'connection refused' }
        Sync-Pending 'u' $null $state -AutoApply
        $copied.Count | Should -Be 0
        Should -Invoke Show-Toast -Times 0
        Should -Invoke Confirm-Pending -Times 0
        Test-Path $state.HistoryPath | Should -BeFalse
    }
}

Describe 'Persisted clipboard order' {
    BeforeEach {
        $script:path = Join-Path $TestDrive "seq-$([guid]::NewGuid()).json"
        Mock Set-Clipboard { }
        Mock Show-Toast { }
    }

    It 'перезапуск и сокращение истории не снимают границу применённых seq' {
        $state = New-ListenerState $path 1
        $null = Invoke-Dictation @{ Text = 'new'; Seq = 200; Id = 'new' } $state
        Add-History $path @(@{ id = 'not-applied'; seq = 300; text = 'pending'; unread = $true }) 1
        $restarted = New-ListenerState $path 1
        $restarted.LastSeq | Should -Be 200
        $r = Invoke-Dictation @{ Text = 'old'; Seq = 100; Id = 'old' } $restarted
        $r.Body.applied | Should -BeFalse
        Should -Invoke Set-Clipboard -Times 1 -Exactly
    }

    It 'применение при старте сохраняет seq, а простой импорт не поднимает его' {
        Mock Get-Pending { @([pscustomobject]@{ id = 'new'; seq = 200; age_s = 1; text = 'new' }) }
        Mock Confirm-Pending { }
        $state = New-ListenerState $path 20
        Sync-Pending 'u' $null $state
        (New-ListenerState $path 20).LastSeq | Should -Be 0
        Remove-Item -LiteralPath $path
        Sync-Pending 'u' $null $state -AutoApply
        (New-ListenerState $path 20).LastSeq | Should -Be 200
    }

    It 'без серверного seq локальное время не поднимает границу после перезапуска' {
        $state = New-ListenerState $path 20
        $null = Invoke-Dictation @{ Text = 'server'; Seq = 100; Id = 'a' } $state
        $null = Invoke-Dictation @{ Text = 'local'; Seq = $null } $state
        $restarted = New-ListenerState $path 20
        $restarted.LastSeq | Should -Be 100
        (Invoke-Dictation @{ Text = 'next'; Seq = 101; Id = 'b' } $restarted).Body.applied | Should -BeTrue
    }
}

Describe 'Confirm-Pending' {
    It 'DELETE с id через запятую и токеном' {
        Mock Start-PendingRequest { @{} }
        Mock Receive-PendingResponse { }
        Confirm-Pending 'https://x/pending' 'Bearer t' @('a b', 'b')
        Should -Invoke Start-PendingRequest -Exactly -Times 1 -ParameterFilter {
            $Url -eq 'https://x/pending?ids=a%20b,b' -and $Method -eq 'DELETE' -and $Auth -eq 'Bearer t' }
        $queue = [Collections.Queue]::new()
        Confirm-Pending 'https://x/pending' 'Bearer t' (1..101) $queue
        $queue.Count | Should -Be 3
    }
}

Describe 'Get-Pending' {
    It 'отклоняет HTTP вне loopback и отсутствие items, пропускает брак' {
        { Assert-PendingUrl 'http://x/pending' } | Should -Throw
        Mock Start-PendingRequest { @{} }
        Mock Receive-PendingResponse { '{}' }
        { Get-Pending 'https://x/pending' 'Bearer t' } | Should -Throw
        Mock Receive-PendingResponse { '{"items":[null,{},{"id":"123456789abc","seq":1,"age_s":5,"text":"привет"}]}' }
        $items = @(Get-Pending 'https://x/pending' 'Bearer t')
        $items.Count | Should -Be 1
        $items[0].text | Should -Be 'привет'
    }
}

Describe 'Invoke-Restore' {
    BeforeEach {
        $script:path = (Join-Path $TestDrive "h-$([guid]::NewGuid()).json")
        Mock Set-Clipboard { }
        Mock Show-Toast { }
    }

    It 'выбранная диктовка — в буфер' {
        Add-History $path @(@{ id = 'a'; seq = 1; text = 'первая'; received = '2026-10-21T10:00:00' },
                            @{ id = 'b'; seq = 2; text = 'вторая'; received = '2026-10-21T10:05:00' }) 20
        Mock Show-HistoryWindow { @{ Action = 'copy'; Item = $Items[1] } }
        Invoke-Restore $path
        Should -Invoke Set-Clipboard -Times 1 -Exactly -ParameterFilter { $Value -eq 'первая' }
    }

    It 'окно закрыто без выбора — буфер не трогается' {
        Add-History $path @(@{ id = 'a'; seq = 1; text = 'первая' }) 20
        Mock Show-HistoryWindow { }
        Invoke-Restore $path
        Should -Invoke Set-Clipboard -Times 0
    }

    It 'сбой записи истории после копирования не прерывает уведомление' {
        Add-History $path @(@{ id = 'a'; seq = 1; text = 'первая'; unread = $true }) 20
        Mock Show-HistoryWindow { @{ Action = 'copy'; Item = $Items[0] } }
        Mock Save-History { throw 'History is busy' }
        { Invoke-Restore $path } | Should -Not -Throw
        Should -Invoke Set-Clipboard -Times 1 -Exactly -ParameterFilter { $Value -eq 'первая' }
        Should -Invoke Show-Toast -Times 1 -Exactly -ParameterFilter { $Title -eq 'В буфере обмена:' }
        @(Read-History $path)[0].unread | Should -BeTrue
    }

    It 'пустая история позволяет открыть окно настройки тихого режима' {
        Mock Show-HistoryWindow { }
        Invoke-Restore $path
        Should -Invoke Show-HistoryWindow -Times 1 -Exactly -ParameterFilter { $Items.Count -eq 0 }
        Should -Invoke Set-Clipboard -Times 0
    }

    It 'ручное восстановление поднимает только живую серверную границу и без понижения' {
        Mock Get-Pending { @([pscustomobject]@{ id = 'a'; seq = 200; age_s = 5; text = 'manual' }) }
        Mock Confirm-Pending { }
        $running = New-ListenerState $path 20
        Sync-Pending 'u' $null $running
        $running.LastSeq | Should -Be 0
        Mock Show-HistoryWindow { @{ Action = 'copy'; Item = $Items | Where-Object id -eq 'a' } }
        Invoke-Restore $path
        (Invoke-Dictation @{ Text = 'old'; Seq = 100; Id = 'b' } $running).Body.reason | Should -Be 'stale'
        Mock Show-HistoryWindow { @{ Action = 'copy'; Item = $Items | Where-Object id -eq 'b' } }
        Invoke-Restore $path
        (New-ListenerState $path 20).LastSeq | Should -Be 200
        Should -Invoke Set-Clipboard -Times 1 -Exactly -ParameterFilter { $Value -eq 'old' }
    }

    It 'отметка о прочтении не меняет буфер и порядок' {
        Add-History $path @(@{ id = 'a'; seq = 200; serverSeq = 200; text = 'первая'; unread = $true }) 20
        Mock Show-HistoryWindow { @{ Action = 'read'; Item = $Items[0] } }
        Invoke-Restore $path
        (Read-History $path).unread | Should -BeFalse
        (New-ListenerState $path 20).LastSeq | Should -Be 0
        Should -Invoke Set-Clipboard -Times 0
        Should -Invoke Show-Toast -Times 0
    }

    It 'живая граница учитывает отметку применения, если запись .seq не удалась' {
        $running = New-ListenerState $path 20
        Add-History $path @(@{ id = 'a'; seq = 200; serverSeq = 200; text = 'first'; unread = $true }) 20
        Mock Show-HistoryWindow { @{ Action = 'copy'; Item = $Items[0] } }
        Mock Save-LastSeq { throw 'seq file locked' }
        Invoke-Restore $path
        Test-Path "$path.seq" | Should -BeFalse
        (Read-History $path).applied | Should -BeTrue
        (Invoke-Dictation @{ Text = 'old'; Seq = 100; Id = 'b' } $running).Body.reason | Should -Be 'stale'
        Should -Invoke Set-Clipboard -Times 1 -Exactly
    }
}

Describe 'Invoke-Request' {
    BeforeEach {
        Mock Set-Clipboard { }
        Mock Show-Toast { }
        $script:state = @{ LastSeq = [long]0; HistoryPath = (Join-Path $TestDrive "h-$([guid]::NewGuid()).json"); HistoryMax = 20 }
        $script:config = @{ ExpectedAuth = 'Bearer AbCd'; MaxBytes = 1KB; TimeoutMs = 300 }
        $script:resp = New-FakeResponse
    }

    It 'диктовка — 200 и JSON-ответ' {
        Invoke-Request (New-FakeRequest) $resp $config $state
        $resp.StatusCode | Should -Be 200
        $resp.ContentType | Should -Match 'application/json'
        (Get-ResponseJson $resp).applied | Should -BeTrue
        $resp.Closed | Should -BeTrue
        Should -Invoke Set-Clipboard -Times 1 -Exactly -ParameterFilter { $Value -eq 'текст' }
    }

    It '<name> — <status>, буфер не тронут' -TestCases @(
        @{ name = 'GET'; status = 405; req = { New-FakeRequest -Method GET } }
        @{ name = 'чужой токен'; status = 401; req = { New-FakeRequest -Auth 'Bearer abcd' } }
        @{ name = 'без токена'; status = 401; req = { New-FakeRequest -Auth '' } }
        @{ name = 'больше предела'; status = 413; req = { New-FakeRequest -Body ('{"message":"' + ('x' * 2KB) + '"}') } }
        @{ name = 'не JSON'; status = 415; req = { New-FakeRequest -ContentType 'application/octet-stream' } }
        @{ name = 'одноэлементный массив'; status = 400; req = { New-FakeRequest -Body '{"message":["hello"]}' } }
    ) {
        Invoke-Request (& $req) $resp $config $state
        $resp.StatusCode | Should -Be $status
        (Get-ResponseJson $resp).ok | Should -BeFalse
        Should -Invoke Set-Clipboard -Times 0
    }

    # Находка 2026-10-21: медленная загрузка держала единственный цикл слушателя.
    It 'прерывает слишком большой chunked запрос' {
        $request = New-FakeRequest -Body ('a' * 1025)
        $request.ContentLength64 = -1
        Invoke-Request $request $resp $config $state
        $resp.StatusCode | Should -Be 413
        Should -Invoke Set-Clipboard -Times 0
    }

    It 'тело не пришло в срок — соединение оборвано, цикл свободен' {
        $stream = New-Object StalledStream
        $sw = [Diagnostics.Stopwatch]::StartNew()
        Invoke-Request (New-FakeRequest -Stream $stream) $resp $config $state
        $sw.ElapsedMilliseconds | Should -BeLessThan 3000
        $stream.Release.Set()
        $resp.Aborted | Should -BeTrue
        Should -Invoke Set-Clipboard -Times 0
    }

    It 'без токена в настройке (CLIPBOARD_AUTH=off) — принимает без заголовка' {
        $config.ExpectedAuth = $null
        Invoke-Request (New-FakeRequest -Auth '') $resp $config $state
        $resp.StatusCode | Should -Be 200
    }
}

Describe 'Период опроса очереди' {
    It 'непрерывные запросы не переносят срок опроса' {
        $script:clock = @{ ElapsedMilliseconds = 0 }
        $script:listener = [pscustomobject]@{ IsListening = $true }
        $event = [pscustomobject]@{}
        $event | Add-Member ScriptMethod WaitOne { param($timeout) $true }
        $event | Add-Member ScriptMethod Close { }
        $wait = [pscustomobject]@{ AsyncWaitHandle = $event }
        $listener | Add-Member ScriptMethod BeginGetContext ({ param($callback, $state) $wait }.GetNewClosure())
        $listener | Add-Member ScriptMethod EndGetContext { param($async) @{ Request = @{}; Response = @{} } }
        Mock Invoke-Request {
            $script:clock.ElapsedMilliseconds += 240000
            if ($script:clock.ElapsedMilliseconds -eq 720000) { $script:listener.IsListening = $false }
        }
        Mock Invoke-HistoryLock { $false }
        Mock Start-PendingRequest { @{ Method = 'GET'; Task = @{ IsCompleted = $true } } }
        Mock Sync-Pending { }

        Invoke-ListenerLoop $listener @{} @{} 'u' 300000 $clock

        Should -Invoke Invoke-Request -Times 3 -Exactly
        Should -Invoke Start-PendingRequest -Times 2 -Exactly
        Should -Invoke Sync-Pending -Times 1 -Exactly -ParameterFilter { $AutoApply }
    }
}


Describe 'Восстановление файлов' {
    BeforeEach {
        $script:path = Join-Path $TestDrive "history-$([guid]::NewGuid()).json"
        Mock Show-Toast { }
        Mock Set-Clipboard { }
    }
    It 'сохраняет повреждённые файлы и снова принимает текст' {
        foreach ($file in @($path, "$path.seq", "$path.quiet")) {
            [IO.File]::WriteAllBytes($file, [byte[]]@(0,0,0))
        }
        $state = New-ListenerState $path 20
        (Invoke-Dictation @{ Text = 'новая'; Seq = 10; Id = 'd' } $state).Status | Should -Be 200
        @(Get-ChildItem -LiteralPath $TestDrive -Filter '*.corrupt.*').Count | Should -Be 3
        Show-CorruptNotice
        Show-CorruptNotice
        Should -Invoke Show-Toast -Times 1 -Exactly -ParameterFilter { $Title -eq 'Восстановление истории' }
        [IO.File]::WriteAllText("$path.seq", '9223372036854775807')
        (New-ListenerState $path 20).LastSeq | Should -Be 10
    }

    It 'после отказа истории та же запись не становится устаревшей' {
        $state = New-ListenerState $path 20
        $data = @{ Text = 'retry'; Seq = 10; Id = 'r' }
        Mock Save-History { throw 'full' }
        (Invoke-Dictation $data $state).Status | Should -Be 503
        $state.LastSeq | Should -Be 0
        Mock Save-History { }
        (Invoke-Dictation $data $state).Body.applied | Should -BeTrue
    }

    It 'сбой файла seq после записи истории не приводит к дублю' {
        Mock Save-LastSeq { throw 'full' }
        $state = New-ListenerState $path 20
        $data = @{ Text = 'retry'; Seq = 10; Id = 'r' }
        (Invoke-Dictation $data $state).Status | Should -Be 200
        (New-ListenerState $path 20).LastSeq | Should -Be 10
        (Invoke-Dictation $data $state).Body.applied | Should -BeTrue
        Should -Invoke Set-Clipboard -Exactly -Times 1
    }

    It 'сохраняет токен в DPAPI текущего пользователя с резервным источником из окружения' {
        $secret = ConvertTo-SecureString 'fake-secret-value' -AsPlainText -Force
        try { Write-LocalFile $path (ConvertFrom-SecureString $secret) } finally { $secret.Dispose() }
        [IO.File]::ReadAllText($path) | Should -Not -Match 'fake-secret-value'
        (Get-ListenerToken $path 'old') | Should -Be 'fake-secret-value'
        (Get-ListenerToken "$path.other" 'old') | Should -Be 'old'
    }

    It 'удаляет управляющие символы, экранирует XML и не разделяет суррогатные пары' {
        $text = 'A' + [char]1 + '<&'
        (Escape-XmlText $text) | Should -Be 'A&lt;&amp;'
        $long = Escape-XmlText (('a' * 248) + '😀😀')
        { [Xml.XmlConvert]::VerifyXmlChars($long) } | Should -Not -Throw
        $long.Length | Should -BeLessOrEqual 250
    }

    It 'массовая отметка не затрагивает пришедшие после открытия окна записи' {
        Add-History $path @(@{ id='a'; seq=1; text='a'; unread=$true }) 20
        $shown = @(Read-History $path)
        Add-History $path @(@{ id='b'; seq=2; text='b'; unread=$true }) 20
        Set-ReadItems $path $shown 20
        @(Read-History $path).unread | Should -Be @($true,$false)
    }
}


Describe 'Loopback и процессы' -Tag Integration {
    It 'HttpClient параллельно с HttpListener получает UTF-8 и не следует редиректу' {
        $socket = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
        $socket.Start()
        $port = $socket.LocalEndpoint.Port
        $socket.Stop()
        $url = "http://127.0.0.1:$port/vtc/"
        $local = [Net.HttpListener]::new()
        $local.Prefixes.Add($url)
        try {
            $local.Start()
            foreach ($code in 200,302) {
                $wait = $local.GetContextAsync()
                $op = Start-PendingRequest $url 'Bearer example' GET $true
                $wait.Wait(3000) | Should -BeTrue
                $ctx = $wait.Result
                $ctx.Request.Headers['X-VTC-Quiet'] | Should -Be '1'
                $ctx.Request.Headers['Authorization'] | Should -Be 'Bearer example'
                $ctx.Response.StatusCode = $code
                $ctx.Response.RedirectLocation = $url
                $ctx.Response.Close((Get-Bytes '{"items":[{"id":"0123456789ab","seq":5,"age_s":0,"text":"привет"}]}'), $false)
                $op.Task.Wait(3000) | Should -BeTrue
                if ($code -eq 302) { { Get-Pending $url '' $op } | Should -Throw }
                else { (Get-Pending $url '' $op).text | Should -Be 'привет' }
            }
        } finally {
            $local.Close()
            if ($script:pendingClient) { $script:pendingClient.Dispose(); $script:pendingClient = $null }
        }
    }

    It 'отдельный процесс ждёт освобождения mutex истории' {
        $path = Join-Path $TestDrive 'shared.json'
        $name = "VtcTest-$([guid]::NewGuid())"
        $ready = [Threading.EventWaitHandle]::new($false, 'ManualReset', $name)
        $source = (Resolve-Path (Join-Path $PSScriptRoot '..\Voice_to_Clipboard.ps1')).Path
        $start = [Diagnostics.ProcessStartInfo]::new()
        $start.FileName = "$PSHOME\powershell.exe"
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.Arguments = "-NoProfile -NonInteractive -Command `"`$ErrorActionPreference='Stop'; . '$source'; [Threading.EventWaitHandle]::OpenExisting('$name').Set() | Out-Null; Invoke-HistoryLock '$path' { [IO.File]::WriteAllText('$path','done') }`""
        $child = [Diagnostics.Process]::new()
        $child.StartInfo = $start
        try {
            Invoke-HistoryLock $path {
                $null = $child.Start()
                $ready.WaitOne(5000) | Should -BeTrue
                $child.WaitForExit(200) | Should -BeFalse
                [IO.File]::Exists($path) | Should -BeFalse
            }
            $child.WaitForExit(5000) | Should -BeTrue
            $child.ExitCode | Should -Be 0
            [IO.File]::ReadAllText($path) | Should -Be 'done'
        } finally { $child.Dispose(); $ready.Dispose() }
    }
}
