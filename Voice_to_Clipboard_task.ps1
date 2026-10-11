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

param([string]$User = "$env:userdomain\$env:username")

$t_dir	= '\'
$t_name	= 'Voice_to_Clipboard'
$t_exe	= 'powershell'
$t_arg	= '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -f "%UserProfile%\Voice_to_Clipboard.ps1"'
$t_user	= $User

Register-ScheduledTask -TaskPath $t_dir -TaskName $t_name -Force `
	-Action $(New-ScheduledTaskAction -Execute $t_exe -Argument $t_arg) `
	-Trigger $(New-ScheduledTaskTrigger -AtLogOn -User $t_user) `
	-Principal $(New-ScheduledTaskPrincipal -UserId $t_user -LogonType Interactive -RunLevel Highest) `
	-Settings $(New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -DisallowHardTerminate)
