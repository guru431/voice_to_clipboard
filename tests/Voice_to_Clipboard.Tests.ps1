# Pester 5+ тесты Voice_to_Clipboard.ps1: файл dot-source'ится ради функций, слушатель не
# стартует. Буфер обмена и toast подменены моками. Запуск — CLAUDE.md, раздел «Тесты».

BeforeAll {
    . (Join-Path $PSScriptRoot '..\Voice_to_Clipboard.ps1')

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
        (Get-Dictation 'application/json' (Get-Bytes '{"text":"привет"}')).Text | Should -Be 'привет'
    }

    It 'text/plain — текст как есть' {
        $d = Get-Dictation 'text/plain; charset=utf-8' (Get-Bytes '{"message":"не JSON, а текст"}')
        $d.Text | Should -Be '{"message":"не JSON, а текст"}'
        $d.Seq | Should -BeNullOrEmpty
    }

    # Находка 2026-10-21: пустое тело, JSON без текста и неверные типы принимались с 200.
    It 'отвергает: <name>' -TestCases @(
        @{ name = 'пустое тело'; ctype = 'application/json'; body = ' '; status = 400 }
        @{ name = 'нет message'; ctype = 'application/json'; body = '{"foo":"x"}'; status = 400 }
        @{ name = 'message не строка'; ctype = 'application/json'; body = '{"message":5}'; status = 400 }
        @{ name = 'message пустой'; ctype = 'application/json'; body = '{"message":"  "}'; status = 400 }
        @{ name = 'массив'; ctype = 'application/json'; body = '["x"]'; status = 400 }
        @{ name = 'битый JSON'; ctype = 'application/json'; body = '{"message":'; status = 400 }
        @{ name = 'seq строкой'; ctype = 'application/json'; body = '{"message":"x","seq":"1"}'; status = 400 }
        @{ name = 'чужой тип'; ctype = 'application/xml'; body = '<x/>'; status = 415 }
        @{ name = 'без типа'; ctype = ''; body = '{"message":"x"}'; status = 415 }
    ) {
        (Get-Dictation $ctype (Get-Bytes $body)).Status | Should -Be $status
    }
}

Describe 'Invoke-Dictation' {
    BeforeEach {
        $script:state = @{ LastSeq = [long]0 }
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
        $r.Body.error | Should -Match 'clipboard busy'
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
}

Describe 'Invoke-Request' {
    BeforeEach {
        Mock Set-Clipboard { }
        Mock Show-Toast { }
        $script:state = @{ LastSeq = [long]0 }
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
    ) {
        Invoke-Request (& $req) $resp $config $state
        $resp.StatusCode | Should -Be $status
        (Get-ResponseJson $resp).ok | Should -BeFalse
        Should -Invoke Set-Clipboard -Times 0
    }

    # Находка 2026-10-21: медленная загрузка держала единственный цикл слушателя.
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
