
$t_dir	= '\'
$t_name	= 'Voice_to_Clipboard'
$t_exe	= 'powershell'
$t_arg	= '-f \"%UserProfile%\Voice_to_Clipboard.ps1\"'
# $t_date	= '01/01/2020'
# $t_time	= '12:00'
$t_unit = 'onstart'
# $t_int	= '1'

# schtasks /create /tn "$t_dir$t_name" /rl highest /tr "$t_exe $t_arg" /sd $t_date /st $t_time /sc $t_unit /mo $t_int /f
schtasks /create /tn "$t_dir$t_name" /rl highest /tr "$t_exe $t_arg" /sc $t_unit /f
Set-ScheduledTask -TaskPath $t_dir -TaskName $t_name -Settings $(New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -DisallowHardTerminate)
Set-ScheduledTask -TaskPath $t_dir -TaskName $t_name -user "$env:userdomain\$env:username" -password $(Get-Credential -Credential $env:userdomain\$env:username).GetNetworkCredential().Password
