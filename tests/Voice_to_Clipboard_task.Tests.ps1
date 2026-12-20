# Установщик: путь задачи, копия слушателя и ярлык должны указывать на профиль целевого
# пользователя. SID, реестр, планировщик и COM подменены; настоящая задача не создаётся.

BeforeAll {
    $script:installer = Join-Path $PSScriptRoot '..\Voice_to_Clipboard_task.ps1'
}

Describe 'Voice_to_Clipboard_task' {
    BeforeEach {
        $script:targetProfile = Join-Path $TestDrive "Moved Profile $([guid]::NewGuid())"
        $programs = Join-Path $targetProfile 'AppData\Roaming\Microsoft\Windows\Start Menu\Programs'
        New-Item -ItemType Directory -Path $programs -Force | Out-Null
        $script:expectedListener = Join-Path $targetProfile 'Voice_to_Clipboard.ps1'
        $script:shortcutPath = Join-Path $programs 'Вернуть диктовку.lnk'
        $script:shortcut = [pscustomobject]@{ TargetPath = ''; Arguments = ''; Description = ''; Path = $shortcutPath }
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
        Mock Get-ScheduledTask { }
        Mock Register-ScheduledTask { }
        Mock Unregister-ScheduledTask { }
    }

    AfterEach { Remove-Variable -Name VtcInstallerFixture -Scope Global -ErrorAction SilentlyContinue }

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
        Should -Invoke netsh.exe -Times 0 -Exactly -ParameterFilter { $args[1] -eq 'delete' }
        $shortcut.Arguments | Should -Be "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$expectedListener`" -Restore"
    }

    It 'не регистрирует задачу, если URLACL не удалось настроить' {
        Mock netsh.exe { $global:LASTEXITCODE = 5 } -ParameterFilter { $args[1] -eq 'add' }
        { & $installer -User 'TARGET\DictationUser' } | Should -Throw '*URLACL*'
        Should -Invoke Register-ScheduledTask -Times 0
        Should -Invoke Copy-Item -Times 0
    }

    It 'повторно использует рабочую резервацию' {
        Mock netsh.exe {
            $global:LASTEXITCODE = 0
            '    SDDL: D:(A;;GX;;;S-1-5-21-test)'
        } -ParameterFilter { $args[1] -eq 'show' }
        & $installer -User 'TARGET\DictationUser'
        Should -Invoke netsh.exe -Times 0 -Exactly -ParameterFilter { $args[1] -in 'add', 'delete' }
    }

    It 'восстанавливает действующую установку при сбое <step>' -TestCases @(
        @{ step = 'delete'; message = '*URLACL delete failed*' }
        @{ step = 'add'; message = '*URLACL add failed*' }
        @{ step = 'copy'; message = '*copy failed*' }
        @{ step = 'register'; message = '*register failed*' }
        @{ step = 'shortcut'; message = '*shortcut failed*' }
    ) {
        $oldSddl = 'D:(A;;GX;;;S-1-5-21-old)'
        # Mocks execute in the installer's script scope. The fixture is scoped to this test process.
        $global:VtcInstallerFixture = @{ Reservation = $oldSddl; Failure = $step; TaskXml = '<Task>old</Task>' }
        [IO.File]::WriteAllText($expectedListener, 'old listener')
        [IO.File]::WriteAllText($shortcutPath, 'old shortcut')
        Mock Get-ScheduledTask { [pscustomobject]@{ TaskPath = '\'; TaskName = 'Voice_to_Clipboard' } }
        Mock Export-ScheduledTask { $global:VtcInstallerFixture.TaskXml }
        Mock netsh.exe {
            $global:LASTEXITCODE = 0
            "    SDDL: $($global:VtcInstallerFixture.Reservation)"
        } -ParameterFilter { $args[1] -eq 'show' }
        Mock netsh.exe {
            if ($global:VtcInstallerFixture.Failure -eq 'delete') {
                $global:LASTEXITCODE = 5
                return
            }
            $global:LASTEXITCODE = 0
            $global:VtcInstallerFixture.Reservation = ''
        } -ParameterFilter { $args[1] -eq 'delete' }
        Mock netsh.exe {
            if ($global:VtcInstallerFixture.Failure -eq 'add') {
                $global:LASTEXITCODE = 5
                return
            }
            $global:LASTEXITCODE = 0
            $global:VtcInstallerFixture.Reservation = 'D:(A;;GX;;;S-1-5-21-test)'
        } -ParameterFilter { $args[1] -eq 'add' -and $args[4] -like '*-test*' }
        Mock netsh.exe {
            $global:LASTEXITCODE = 0
            $global:VtcInstallerFixture.Reservation = 'D:(A;;GX;;;S-1-5-21-old)'
        } -ParameterFilter { $args[1] -eq 'add' -and $args[4] -like '*-old*' }
        Mock Copy-Item {
            [IO.File]::WriteAllText($Destination, 'new listener')
            if ($global:VtcInstallerFixture.Failure -eq 'copy') { Write-Error 'copy failed' }
        }
        Mock Register-ScheduledTask {
            if ($Xml) { $global:VtcInstallerFixture.TaskXml = $Xml; return }
            $global:VtcInstallerFixture.TaskXml = '<Task>new</Task>'
            if ($global:VtcInstallerFixture.Failure -eq 'register') { Write-Error 'register failed' }
        }
        $shortcut | Add-Member ScriptMethod Save {
            [IO.File]::WriteAllText($this.Path, 'new shortcut')
            if ($global:VtcInstallerFixture.Failure -eq 'shortcut') { throw 'shortcut failed' }
        } -Force

        { & $installer -User 'TARGET\DictationUser' } | Should -Throw $message
        $global:VtcInstallerFixture.Reservation | Should -Be $oldSddl
        $global:VtcInstallerFixture.TaskXml | Should -Be '<Task>old</Task>'
        [IO.File]::ReadAllText($expectedListener) | Should -Be 'old listener'
        [IO.File]::ReadAllText($shortcutPath) | Should -Be 'old shortcut'
    }
}
