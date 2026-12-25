# Ставит задачу Voice_to_Clipboard на work. Запускать от имени пользователя в PowerShell
# «от администратора» либо удалённо от администратора с -User <компьютер\пользователь>.
#
# Слушатель кладёт текст в буфер обмена и показывает toast — то и другое существует только
# в интерактивной сессии пользователя. Поэтому задача стартует при его входе и работает в
# его сессии (Interactive): пароль не нужен и нигде не хранится. Прежний вариант ставил
# задачу «при старте» с паролем, который передавался открытым текстом в -password.
# URLACL grants the target user access to the listener prefix; the task runs Limited.
# -WindowStyle Hidden — иначе в сессии пользователя висит консоль слушателя (при входе она
# мелькает на долю секунды). Остановить — «Завершить» в Планировщике или Stop-ScheduledTask.
# -ExecutionPolicy Bypass — при политике Restricted задача числилась бы запущенной, а скрипт
# слушателя не выполнялся бы вовсе.
# Скрипт ставится в Program Files. Запись от администратора в профиль не требуется.
param([string]$User, [string]$ListenHost = '127.0.0.1', [string]$AllowFromIp,
      [switch]$Restart, [switch]$Force)

$ErrorActionPreference = 'Stop'
$t_dir = '\'
$t_name = 'Voice_to_Clipboard'
$t_exe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$address = [Net.IPAddress]::Parse($ListenHost)
if ($address.AddressFamily -ne 'InterNetwork' -or $address.Equals([Net.IPAddress]::Any)) {
    throw 'ListenHost должен быть конкретным IPv4'
}
$ListenHost = $address.IPAddressToString
if ($AllowFromIp) {
    $remote = [Net.IPAddress]::Parse($AllowFromIp)
    if ($remote.AddressFamily -ne 'InterNetwork' -or $remote.Equals([Net.IPAddress]::Any)) { throw 'Invalid AllowFromIp' }
    $AllowFromIp = $remote.IPAddressToString
}

if (-not $User) {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
    $desktop = Get-Process -Name explorer -IncludeUserName -ErrorAction SilentlyContinue |
        Where-Object { $_.SessionId -eq $session -and $_.UserName -eq $identity.Name }
    if (-not $desktop) { throw 'Укажите -User для целевого интерактивного сеанса' }
    $User = $identity.Name
}
if ($User.StartsWith('.\')) { $User = "$env:COMPUTERNAME\$($User.Substring(2))" }
$sid = (New-Object Security.Principal.NTAccount($User)).Translate([Security.Principal.SecurityIdentifier]).Value
$profileDir = (Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\$sid" -ErrorAction Stop).ProfileImagePath
$settingsKey = "Registry::HKEY_USERS\$sid\Environment"
if (Test-Path -LiteralPath $settingsKey) {
    $envUser = Get-ItemProperty -LiteralPath $settingsKey
    $dpapi = Join-Path $profileDir 'AppData\Local\Voice_to_Clipboard\token.dpapi'
    if (-not $envUser.CLIPBOARD_TOKEN -and -not [IO.File]::Exists($dpapi) -and
        -not ([Net.IPAddress]::IsLoopback($address) -and $envUser.CLIPBOARD_AUTH -eq 'off')) {
        if ($Restart) { throw 'Перед -Restart задайте CLIPBOARD_TOKEN или воспользуйтесь -SetToken' }
        Write-Warning 'Задайте токен приёмника перед первым запуском'
    }
    if ($envUser.VTC_PENDING_URL) {
        $url = [Uri]$envUser.VTC_PENDING_URL
        if (-not $url.IsAbsoluteUri -or $url.UserInfo -or $url.Query -or $url.Fragment -or
            ($url.Scheme -ne 'https' -and -not ($url.Scheme -eq 'http' -and $url.IsLoopback))) { throw 'Invalid VTC_PENDING_URL' }
    } else { Write-Warning 'VTC_PENDING_URL не задан, опрос очереди отключён' }
} else {
    Write-Warning 'Профиль не загружен, проверка переменных и перезапуск пропущены'
    $Restart = $false
}

function Assert-PlainPath([string]$Path) {
    while ($Path) {
        if ((Test-Path -LiteralPath $Path) -and
            ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Reparse point: $Path"
        }
        $Path = [IO.Path]::GetDirectoryName($Path)
    }
}

$base = (Get-Item -LiteralPath ([Environment]::GetFolderPath('ProgramFiles'))).FullName
$programs = (Get-Item -LiteralPath ([Environment]::GetFolderPath('CommonPrograms'))).FullName
$installDir = Join-Path $base $t_name
$listener = Join-Path $installDir 'Voice_to_Clipboard.ps1'
$source = Join-Path $PSScriptRoot 'Voice_to_Clipboard.ps1'
$shortcut = Join-Path $programs 'Вернуть диктовку.lnk'
Assert-PlainPath $listener
Assert-PlainPath $shortcut
$t_arg = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$listener`" -ListenHost $ListenHost"
foreach ($file in @($source, $t_exe)) {
    if (-not [IO.File]::Exists($file)) { throw "Required file missing: $file" }
}
if (-not [IO.Directory]::Exists($programs)) { throw "Start menu directory missing: $programs" }
$tokens = $null
$parseErrors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($source, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw "Invalid listener script: $($parseErrors[0].Message)" }

$action = New-ScheduledTaskAction -Execute $t_exe -Argument $t_arg -ErrorAction Stop
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $sid -ErrorAction Stop
$principal = New-ScheduledTaskPrincipal -UserId $sid -LogonType Interactive -RunLevel Limited -ErrorAction Stop
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ErrorAction Stop
$lnk = (New-Object -ComObject WScript.Shell -ErrorAction Stop).CreateShortcut($shortcut)
$lnk.TargetPath = $t_exe
$lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$listener`" -Restore"
$lnk.Description = 'Вернуть одну из последних диктовок в буфер обмена'

function Set-UrlReservation([string]$Verb, [string]$Prefix, [string]$Sddl) {
    $argsForNetsh = @('http', $Verb, 'urlacl', "url=$Prefix")
    if ($Sddl) { $argsForNetsh += "sddl=$Sddl" }
    & netsh.exe @argsForNetsh | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "URLACL $Verb failed (exit $LASTEXITCODE); run the installer as administrator" }
}

function Find-ListenerTask {
    Get-ScheduledTask -ErrorAction Stop | Where-Object { $_.TaskPath -eq $t_dir -and $_.TaskName -eq $t_name }
}

function Restore-File([string]$Path, [byte[]]$Previous) {
    if ([IO.File]::Exists($Path)) { [IO.File]::SetAttributes($Path, 'Normal') }
    if ($null -ne $Previous) { [IO.File]::WriteAllBytes($Path, $Previous) }
    elseif ([IO.File]::Exists($Path)) { Remove-Item -LiteralPath $Path -ErrorAction Stop }
}

$prefix = "http://${ListenHost}:8123/clipboard/"
$desiredSddl = "D:(A;;GX;;;$sid)"
$show = (& netsh.exe http show urlacl "url=$prefix") -join "`n"
if ($LASTEXITCODE -ne 0) { throw "URLACL query failed (exit $LASTEXITCODE)" }
# netsh localizes the labels in this output, but the SDDL uses the same syntax.
$sddl = [regex]::Match($show, '(?m)^\s*[^:\r\n]+:\s*((?:O:|G:|D:|S:)\S+)\s*$')
$previousSddl = $sddl.Groups[1].Value
if (-not $previousSddl -and $show.IndexOf($prefix, [StringComparison]::OrdinalIgnoreCase) -ge 0) { throw 'URLACL exists but could not be read' }
$existingTask = Find-ListenerTask
if ($existingTask.Principal.LogonType -in 'Password','InteractiveOrPassword') {
    throw 'Задача с паролем требует отдельной миграции. Её пароль не экспортируется.'
}
$previousTask = if ($existingTask) { Export-ScheduledTask -TaskPath $t_dir -TaskName $t_name -ErrorAction Stop }
$previousListener = if ([IO.File]::Exists($listener)) { , [IO.File]::ReadAllBytes($listener) }
$previousShortcut = if ([IO.File]::Exists($shortcut)) { , [IO.File]::ReadAllBytes($shortcut) }
$newReservation = $urlChanged = $fileChanged = $taskChanged = $shortcutChanged = $false

$different = -not $previousSddl -or
    [Security.AccessControl.RawSecurityDescriptor]::new($previousSddl).GetSddlForm('Access') -cne
    [Security.AccessControl.RawSecurityDescriptor]::new($desiredSddl).GetSddlForm('Access')
if ($previousSddl -and $different -and -not $Force) {
    throw 'URLACL содержит другие права. Проверьте владельца перед заменой с -Force.'
}
$rule = "Voice_to_Clipboard-$ListenHost-$AllowFromIp"
$firewallAdded = $false
try {
    if ($different) {
        if ($previousSddl) {
            Set-UrlReservation 'delete' $prefix
            $urlChanged = $true
        }
        Set-UrlReservation 'add' $prefix $desiredSddl
        $urlChanged = $true
        $newReservation = $true
    }
    $null = [IO.Directory]::CreateDirectory($installDir)
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetSecurityDescriptorSddlForm('D:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;GRGX;;;BU)')
    Set-Acl -LiteralPath $installDir -AclObject $acl -ErrorAction Stop
    if ($source -ne $listener) {
        $fileChanged = $true
        Copy-Item -LiteralPath $source -Destination $listener -Force -ErrorAction Stop
    }
    $fileAcl = [Security.AccessControl.FileSecurity]::new()
    $fileAcl.SetSecurityDescriptorSddlForm('D:P(A;;FA;;;BA)(A;;FA;;;SY)(A;;GRGX;;;BU)')
    Set-Acl -LiteralPath $listener -AclObject $fileAcl -ErrorAction Stop
    if ($AllowFromIp -and -not (Get-NetFirewallRule -Name $rule -ErrorAction SilentlyContinue)) {
        $null = New-NetFirewallRule -Name $rule -DisplayName $rule -Direction Inbound -Protocol TCP -LocalPort 8123 `
            -LocalAddress $ListenHost -RemoteAddress $AllowFromIp -Action Allow -ErrorAction Stop
        $firewallAdded = $true
    }
    $taskChanged = $true
    $task = Register-ScheduledTask -TaskPath $t_dir -TaskName $t_name -Force -Action $action -Trigger $trigger `
        -Principal $principal -Settings $settings -ErrorAction Stop
    $shortcutChanged = $true
    $lnk.Save()
    $task
} catch {
    $rollback = @()
    if ($firewallAdded) {
        try { Remove-NetFirewallRule -Name $rule -ErrorAction Stop } catch { $rollback += "firewall: $_" }
    }
    if ($shortcutChanged) {
        try { Restore-File $shortcut $previousShortcut } catch { $rollback += "shortcut: $_" }
    }
    if ($fileChanged) {
        try { Restore-File $listener $previousListener } catch { $rollback += "listener: $_" }
    }
    if ($urlChanged) {
        try {
            if ($newReservation) { Set-UrlReservation 'delete' $prefix }
            if ($previousSddl) { Set-UrlReservation 'add' $prefix $previousSddl }
        } catch { $rollback += "URLACL: $_" }
    }
    if ($taskChanged) {
        try {
            if ($previousTask) {
                Register-ScheduledTask -TaskPath $t_dir -TaskName $t_name -Xml $previousTask -Force -ErrorAction Stop | Out-Null
            } elseif (Find-ListenerTask) {
                Unregister-ScheduledTask -TaskPath $t_dir -TaskName $t_name -Confirm:$false -ErrorAction Stop
            }
        } catch { $rollback += "scheduled task: $_" }
    }
    if ($rollback.Count) { throw "Installation failed: $_. Rollback failed: $($rollback -join ' | ')" }
    throw
}


if ($Restart) {
    $interactive = Get-Process -Name explorer -IncludeUserName -ErrorAction SilentlyContinue |
        Where-Object { $_.UserName -eq $User }
    if (-not $interactive) {
        Write-Warning 'Целевой пользователь не вошёл в систему. Задача запустится при входе.'
        return
    }
    Add-Type -AssemblyName System.Net.Http
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $false
    $probe = [Net.Http.HttpClient]::new($handler)
    $probe.Timeout = [TimeSpan]::FromSeconds(1)
    function Test-Listener {
        try {
            $response = $probe.GetAsync($prefix).GetAwaiter().GetResult()
            return [int]$response.StatusCode -eq 405
        } catch { return $false }
        finally { if ($response) { $response.Dispose() } }
    }
    try {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        if ((Find-ListenerTask).State -eq 'Running') {
            Stop-ScheduledTask -TaskPath $t_dir -TaskName $t_name
        }
        while ((Find-ListenerTask).State -ne 'Ready' -or (Test-Listener)) {
            if ($timer.Elapsed.TotalSeconds -gt 20) { throw 'Прежняя задача не остановлена или адрес занят' }
            Start-Sleep -Milliseconds 250
        }
        Start-ScheduledTask -TaskPath $t_dir -TaskName $t_name
        $timer.Restart()
        while (-not (Test-Listener)) {
            if ($timer.Elapsed.TotalSeconds -gt 30) { throw 'Нет ответа 405. Проверьте listener.log целевого пользователя.' }
            Start-Sleep -Milliseconds 500
        }
        Write-Output "Проверка $prefix — HTTP 405"
    } finally { $probe.Dispose() }
}
