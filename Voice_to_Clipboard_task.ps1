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
$profileDir = (Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\$sid").ProfileImagePath
$listener = Join-Path $profileDir 'Voice_to_Clipboard.ps1'
$t_arg = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$listener`""
$source = Join-Path $PSScriptRoot 'Voice_to_Clipboard.ps1'
if ($source -ne $listener) { Copy-Item -LiteralPath $source -Destination $listener -ErrorAction Stop }

# Replace only this application's reservation, including on a repeated installation.
# A missing reservation is expected on first install; the add below must succeed.
$prefix = 'http://+:8123/clipboard/'
& netsh.exe http delete urlacl "url=$prefix" | Out-Null
& netsh.exe http add urlacl "url=$prefix" "sddl=D:(A;;GX;;;$sid)" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "URLACL setup failed (exit $LASTEXITCODE); run the installer as administrator" }

Register-ScheduledTask -TaskPath $t_dir -TaskName $t_name -Force `
	-Action $(New-ScheduledTaskAction -Execute $t_exe -Argument $t_arg) `
	-Trigger $(New-ScheduledTaskTrigger -AtLogOn -User $t_user) `
	-Principal $(New-ScheduledTaskPrincipal -UserId $t_user -LogonType Interactive -RunLevel Limited) `
	-Settings $(New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -DisallowHardTerminate)

# Ярлык «Вернуть диктовку» в меню «Пуск» того же пользователя: выбор одной из последних диктовок
# обратно в буфер (Voice_to_Clipboard.ps1 -Restore).
$lnk = (New-Object -ComObject WScript.Shell).CreateShortcut("$profileDir\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Вернуть диктовку.lnk")
$lnk.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$listener`" -Restore"
$lnk.Description = 'Вернуть одну из последних диктовок в буфер обмена'
$lnk.Save()
