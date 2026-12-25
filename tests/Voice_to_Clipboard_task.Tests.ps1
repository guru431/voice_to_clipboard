#Requires -Modules @{ ModuleName='Pester'; ModuleVersion='5.5' }
# Установка в тестовый каталог, без записи в планировщик, реестр и сетевые правила.

BeforeAll {
    $script:installer = Join-Path $PSScriptRoot '..\Voice_to_Clipboard_task.ps1'
}

Describe 'Voice_to_Clipboard_task' {
    BeforeEach {
        $script:targetProfile = Join-Path $TestDrive "Moved Profile $([guid]::NewGuid())"
        $script:programs = Join-Path $targetProfile 'CommonPrograms'
        $dir = Join-Path $targetProfile 'Voice_to_Clipboard'
        New-Item -ItemType Directory -Path $programs, $dir -Force | Out-Null
        $script:expectedListener = Join-Path $dir 'Voice_to_Clipboard.ps1'
        Mock Get-Item { [pscustomobject]@{ FullName = $targetProfile } } -ParameterFilter {
            $LiteralPath -eq [Environment]::GetFolderPath('ProgramFiles')
        }
        Mock Get-Item { [pscustomobject]@{ FullName = (Join-Path $targetProfile 'CommonPrograms') } } -ParameterFilter {
            $LiteralPath -eq [Environment]::GetFolderPath('CommonPrograms')
        }
        Mock Set-Acl { }
        Mock Test-Path { [IO.Directory]::Exists($LiteralPath) -or [IO.File]::Exists($LiteralPath) }
        Mock Test-Path { $true } -ParameterFilter { "$LiteralPath" -like 'Registry::HKEY_USERS*' }
        $script:shortcutPath = Join-Path $programs 'Вернуть диктовку.lnk'
        $script:shortcut = [pscustomobject]@{ TargetPath = ''; Arguments = ''; Description = ''; Path = $shortcutPath }
        $shortcut = $script:shortcut
        $shortcut | Add-Member ScriptMethod Save { }
        $account = [pscustomobject]@{}
        $account | Add-Member ScriptMethod Translate { param($type) [pscustomobject]@{ Value = 'S-1-5-21-1-2-3-1001' } }
        $shell = [pscustomobject]@{}
        $shell | Add-Member ScriptMethod CreateShortcut ({ param($path) $shortcut }.GetNewClosure())
        Mock New-Object { $account } -ParameterFilter { $TypeName -eq 'Security.Principal.NTAccount' }
        Mock New-Object { $shell } -ParameterFilter { $ComObject -eq 'WScript.Shell' }
        Mock Get-ItemProperty { [pscustomobject]@{ ProfileImagePath = $targetProfile; CLIPBOARD_TOKEN = "test"; VTC_PENDING_URL = "https://voice.test/vtc/clipboard/pending" } }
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

    It 'запускает копию в защищённом каталоге без повышения прав и резервирует только URL слушателя' {
        & $installer -User 'TARGET\DictationUser'

        Should -Invoke Set-Acl -Times 2 -Exactly
        Should -Invoke New-ScheduledTaskSettingsSet -Times 1 -Exactly -ParameterFilter {
            -not $DisallowHardTerminate -and $RestartCount -eq 3 -and $RestartInterval.TotalMinutes -eq 1
        }
        Should -Invoke New-ScheduledTaskTrigger -ParameterFilter { $AtLogOn -and $User -eq 'S-1-5-21-1-2-3-1001' }
        Should -Invoke Register-ScheduledTask -Times 1 -Exactly -ParameterFilter {
            $TaskName -eq 'Voice_to_Clipboard' -and $Force -and $Action -and $Principal -and $Trigger -and $Settings
        }
        Should -Invoke Copy-Item -Times 1 -Exactly -ParameterFilter { $Destination -eq $expectedListener }
        Should -Invoke New-ScheduledTaskAction -Times 1 -Exactly -ParameterFilter {
            $Argument -eq "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$expectedListener`" -ListenHost 127.0.0.1"
        }
        Should -Invoke New-ScheduledTaskPrincipal -Times 1 -Exactly -ParameterFilter {
            $UserId -eq 'S-1-5-21-1-2-3-1001' -and $LogonType -eq 'Interactive' -and $RunLevel -eq 'Limited'
        }
        Should -Invoke netsh.exe -Times 1 -Exactly -ParameterFilter {
            ($args -join '|') -eq 'http|add|urlacl|url=http://127.0.0.1:8123/clipboard/|sddl=D:(A;;GX;;;S-1-5-21-1-2-3-1001)'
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
            '    SDDL: D:(A;;GX;;;S-1-5-21-1-2-3-1001)'
        } -ParameterFilter { $args[1] -eq 'show' }
        & $installer -User 'TARGET\DictationUser'
        Should -Invoke netsh.exe -Times 0 -Exactly -ParameterFilter { $args[1] -in 'add', 'delete' }
    }

    It 'привязывает слушатель и правило к адресам туннеля' {
        Mock Get-NetFirewallRule { }
        Mock New-NetFirewallRule { }
        & $installer -User 'TARGET\DictationUser' -ListenHost '10.77.0.2' -AllowFromIp '10.77.0.1'
        Should -Invoke New-NetFirewallRule -Times 1 -Exactly -ParameterFilter {
            $LocalAddress -eq '10.77.0.2' -and $RemoteAddress -eq '10.77.0.1' -and
            $LocalPort -eq 8123 -and $Direction -eq 'Inbound' -and $Protocol -eq 'TCP'
        }
        Should -Invoke New-ScheduledTaskAction -ParameterFilter { $Argument -like '*-ListenHost 10.77.0.2' }
        Should -Invoke netsh.exe -ParameterFilter { $args[1] -eq 'add' -and $args[3] -eq 'url=http://10.77.0.2:8123/clipboard/' }
    }

    It 'не заменяет чужой URLACL и не перезаписывает задачу с паролем' {
        Mock netsh.exe {
            $global:LASTEXITCODE = 0
            ' SDDL: D:(A;;GX;;;S-1-5-21-1-2-3-1002)'
        } -ParameterFilter { $args[1] -eq 'show' }
        { & $installer -User '.\DictationUser' } | Should -Throw '*URLACL*'
        Mock Get-ScheduledTask { [pscustomobject]@{
            TaskPath='\'; TaskName='Voice_to_Clipboard'; Principal=@{ LogonType='Password' }
        } }
        { & $installer -User '.\DictationUser' -Force } | Should -Throw '*паролем*'
        Should -Invoke Register-ScheduledTask -Times 0
        Should -Invoke netsh.exe -Times 0 -ParameterFilter { $args[1] -ne 'show' }
    }

    It 'откатывает новую установку после сбоя ярлыка' {
        Mock Copy-Item { [IO.File]::WriteAllText($Destination, 'new') }
        $shortcut | Add-Member ScriptMethod Save {
            [IO.File]::WriteAllText($this.Path, 'new')
            throw 'save failed'
        } -Force
        Mock Register-ScheduledTask { $global:VtcInstallerFixture = $true }
        Mock Get-ScheduledTask {
            if ($global:VtcInstallerFixture) { [pscustomobject]@{ TaskPath='\'; TaskName='Voice_to_Clipboard' } }
        }
        { & $installer -User 'TARGET\DictationUser' } | Should -Throw '*save failed*'
        Should -Invoke Unregister-ScheduledTask -Times 1 -Exactly
        Should -Invoke netsh.exe -Times 1 -Exactly -ParameterFilter { $args[1] -eq 'delete' }
        [IO.File]::Exists($shortcutPath) | Should -BeFalse
        [IO.File]::Exists($expectedListener) | Should -BeFalse
    }

    It 'восстанавливает действующую установку при сбое <step>' -TestCases @(
        @{ step = 'delete'; message = '*URLACL delete failed*' }
        @{ step = 'add'; message = '*URLACL add failed*' }
        @{ step = 'copy'; message = '*copy failed*' }
        @{ step = 'register'; message = '*register failed*' }
        @{ step = 'shortcut'; message = '*shortcut failed*' }
    ) {
        $oldSddl = 'D:(A;;GX;;;S-1-5-21-1-2-3-1002)'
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
            $global:VtcInstallerFixture.Reservation = 'D:(A;;GX;;;S-1-5-21-1-2-3-1001)'
        } -ParameterFilter { $args[1] -eq 'add' -and $args[4] -like '*-1001*' }
        Mock netsh.exe {
            $global:LASTEXITCODE = 0
            $global:VtcInstallerFixture.Reservation = 'D:(A;;GX;;;S-1-5-21-1-2-3-1002)'
        } -ParameterFilter { $args[1] -eq 'add' -and $args[4] -like '*-1002*' }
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

        { & $installer -User 'TARGET\DictationUser' -Force } | Should -Throw $message
        $global:VtcInstallerFixture.Reservation | Should -Be $oldSddl
        $global:VtcInstallerFixture.TaskXml | Should -Be '<Task>old</Task>'
        [IO.File]::ReadAllText($expectedListener) | Should -Be 'old listener'
        [IO.File]::ReadAllText($shortcutPath) | Should -Be 'old shortcut'
    }
}
