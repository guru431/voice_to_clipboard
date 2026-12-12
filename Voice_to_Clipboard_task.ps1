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
# Voice_to_Clipboard.ps1 должен лежать рядом с установщиком: тот кладёт его в профиль
# пользователя, где слушатель ищут задача и ярлык. Без файла задача тоже числилась бы
# запущенной, а слушатель молча не работал бы.

param([string]$User = "$env:userdomain\$env:username")

$t_dir	= '\'
$t_name	= 'Voice_to_Clipboard'
$t_exe	= "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$t_user	= $User

# Профиль — по SID: установщик может работать от другой учётки (по SSH).
$sid = (New-Object Security.Principal.NTAccount($t_user)).Translate([Security.Principal.SecurityIdentifier]).Value
$profileDir = (Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\$sid" -ErrorAction Stop).ProfileImagePath
$listener = Join-Path $profileDir 'Voice_to_Clipboard.ps1'
$t_arg = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$listener`""
$source = Join-Path $PSScriptRoot 'Voice_to_Clipboard.ps1'

$programs = Join-Path $profileDir 'AppData\Roaming\Microsoft\Windows\Start Menu\Programs'
$shortcut = Join-Path $programs 'Вернуть диктовку.lnk'
foreach ($file in @($source, $t_exe)) {
    if (-not [IO.File]::Exists($file)) { throw "Required file missing: $file" }
}
if (-not [IO.Directory]::Exists($programs)) { throw "Start menu directory missing: $programs" }
$tokens = $null
$parseErrors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($source, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw "Invalid listener script: $($parseErrors[0].Message)" }

$action = New-ScheduledTaskAction -Execute $t_exe -Argument $t_arg -ErrorAction Stop
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $t_user -ErrorAction Stop
$principal = New-ScheduledTaskPrincipal -UserId $t_user -LogonType Interactive -RunLevel Limited -ErrorAction Stop
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -DisallowHardTerminate -ErrorAction Stop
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
    if ($null -ne $Previous) { [IO.File]::WriteAllBytes($Path, $Previous) }
    elseif ([IO.File]::Exists($Path)) { Remove-Item -LiteralPath $Path -ErrorAction Stop }
}

$prefix = 'http://+:8123/clipboard/'
$desiredSddl = "D:(A;;GX;;;$sid)"
$show = (& netsh.exe http show urlacl "url=$prefix") -join "`n"
if ($LASTEXITCODE -ne 0) { throw "URLACL query failed (exit $LASTEXITCODE)" }
# netsh localizes the labels in this output, but the SDDL uses the same syntax.
$sddl = [regex]::Match($show, '(?m)^\s*[^:\r\n]+:\s*((?:O:|G:|D:|S:)\S+)\s*$')
$previousSddl = $sddl.Groups[1].Value
if (-not $previousSddl -and $show.Contains($prefix)) { throw 'URLACL exists but could not be read' }
$previousTask = if (Find-ListenerTask) { Export-ScheduledTask -TaskPath $t_dir -TaskName $t_name -ErrorAction Stop }
$previousListener = if ([IO.File]::Exists($listener)) { , [IO.File]::ReadAllBytes($listener) }
$previousShortcut = if ([IO.File]::Exists($shortcut)) { , [IO.File]::ReadAllBytes($shortcut) }
$newReservation = $urlChanged = $fileChanged = $taskChanged = $shortcutChanged = $false

try {
    if ($previousSddl -cne $desiredSddl) {
        if ($previousSddl) {
            Set-UrlReservation 'delete' $prefix
            $urlChanged = $true
        }
        Set-UrlReservation 'add' $prefix $desiredSddl
        $urlChanged = $true
        $newReservation = $true
    }
    if ($source -ne $listener) {
        $fileChanged = $true
        Copy-Item -LiteralPath $source -Destination $listener -ErrorAction Stop
    }
    $taskChanged = $true
    $task = Register-ScheduledTask -TaskPath $t_dir -TaskName $t_name -Force -Action $action -Trigger $trigger `
        -Principal $principal -Settings $settings -ErrorAction Stop
    $shortcutChanged = $true
    $lnk.Save()
    $task
} catch {
    $rollback = @()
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
