# Установщик: путь задачи, копия слушателя и ярлык должны указывать на профиль целевого
# пользователя. SID, реестр, планировщик и COM подменены; настоящая задача не создаётся.

BeforeAll {
    $script:installer = Join-Path $PSScriptRoot '..\Voice_to_Clipboard_task.ps1'
}

Describe 'Voice_to_Clipboard_task' {
    BeforeEach {
        $script:targetProfile = Join-Path $TestDrive 'Moved Profile'
        $script:expectedListener = Join-Path $targetProfile 'Voice_to_Clipboard.ps1'
        $script:shortcut = [pscustomobject]@{ TargetPath = ''; Arguments = ''; Description = '' }
        $shortcut = $script:shortcut
        $shortcut | Add-Member ScriptMethod Save { }
        $account = [pscustomobject]@{}
        $account | Add-Member ScriptMethod Translate { param($type) [pscustomobject]@{ Value = 'S-1-5-21-test' } }
        $shell = [pscustomobject]@{}
        $shell | Add-Member ScriptMethod CreateShortcut ({ param($path) $shortcut }.GetNewClosure())
        Mock New-Object { $account } -ParameterFilter { $TypeName -eq 'Security.Principal.NTAccount' }
        Mock New-Object { $shell } -ParameterFilter { $ComObject -eq 'WScript.Shell' }
        Mock Get-ItemProperty { [pscustomobject]@{ ProfileImagePath = $targetProfile } }
        Mock Copy-Item { }
        Mock netsh.exe { $global:LASTEXITCODE = 0 }
        Mock New-ScheduledTaskAction { [Microsoft.Management.Infrastructure.CimInstance]::new('MSFT_TaskAction') }
        Mock New-ScheduledTaskTrigger { [Microsoft.Management.Infrastructure.CimInstance]::new('MSFT_TaskTrigger') }
        Mock New-ScheduledTaskPrincipal { [Microsoft.Management.Infrastructure.CimInstance]::new('MSFT_TaskPrincipal') }
        Mock New-ScheduledTaskSettingsSet { [Microsoft.Management.Infrastructure.CimInstance]::new('MSFT_TaskSettings') }
        Mock Register-ScheduledTask { }
    }

    It 'запускает копию в целевом профиле без повышения прав и резервирует только URL слушателя' {
        & $installer -User 'TARGET\DictationUser'

        Should -Invoke Copy-Item -Times 1 -Exactly -ParameterFilter { $Destination -eq $expectedListener }
        Should -Invoke New-ScheduledTaskAction -Times 1 -Exactly -ParameterFilter {
            $Argument -eq "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$expectedListener`""
        }
        Should -Invoke New-ScheduledTaskPrincipal -Times 1 -Exactly -ParameterFilter {
            $UserId -eq 'TARGET\DictationUser' -and $LogonType -eq 'Interactive' -and $RunLevel -eq 'Limited'
        }
        Should -Invoke netsh.exe -Times 1 -Exactly -ParameterFilter {
            ($args -join '|') -eq 'http|add|urlacl|url=http://+:8123/clipboard/|sddl=D:(A;;GX;;;S-1-5-21-test)'
        }
        $shortcut.Arguments | Should -Be "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$expectedListener`" -Restore"
    }

    It 'не регистрирует задачу, если URLACL не удалось настроить' {
        Mock netsh.exe { $global:LASTEXITCODE = 5 }
        { & $installer -User 'TARGET\DictationUser' } | Should -Throw '*URLACL*'
        Should -Invoke Register-ScheduledTask -Times 0
    }
}
