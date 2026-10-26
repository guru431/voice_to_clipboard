# Ставит задачу Voice_to_Clipboard на work. Запускать от имени пользователя в PowerShell
# «от администратора» либо удалённо от администратора с -User <компьютер\пользователь>.
#
# Слушатель кладёт текст в буфер обмена и показывает toast — то и другое существует только
# в интерактивной сессии пользователя. Поэтому задача стартует при его входе и работает в
# его сессии (Interactive): пароль не нужен и нигде не хранится. Прежний вариант ставил
# задачу «при старте» с паролем, который передавался открытым текстом в -password.
# RunLevel Highest — HttpListener'у на префиксе http://+:8123/ нужны права администратора.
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
$t_exe	= 'powershell'
$t_arg	= '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -f "%UserProfile%\Voice_to_Clipboard.ps1"'
$t_user	= $User

# Профиль — по SID: установщик может работать от другой учётки (по SSH).
$sid = (New-Object Security.Principal.NTAccount($t_user)).Translate([Security.Principal.SecurityIdentifier]).Value
$profileDir = (Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\$sid").ProfileImagePath
$listener = Join-Path $profileDir 'Voice_to_Clipboard.ps1'
$source = Join-Path $PSScriptRoot 'Voice_to_Clipboard.ps1'
if ($source -ne $listener) { Copy-Item -LiteralPath $source -Destination $listener -ErrorAction Stop }

Register-ScheduledTask -TaskPath $t_dir -TaskName $t_name -Force `
	-Action $(New-ScheduledTaskAction -Execute $t_exe -Argument $t_arg) `
	-Trigger $(New-ScheduledTaskTrigger -AtLogOn -User $t_user) `
	-Principal $(New-ScheduledTaskPrincipal -UserId $t_user -LogonType Interactive -RunLevel Highest) `
	-Settings $(New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -DisallowHardTerminate)

# Ярлык «Вернуть диктовку» в меню «Пуск» того же пользователя: выбор одной из последних диктовок
# обратно в буфер (Voice_to_Clipboard.ps1 -Restore).
$lnk = (New-Object -ComObject WScript.Shell).CreateShortcut("$profileDir\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Вернуть диктовку.lnk")
$lnk.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$listener`" -Restore"
$lnk.Description = 'Вернуть одну из последних диктовок в буфер обмена'
$lnk.Save()
