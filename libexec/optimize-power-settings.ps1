param(
    [switch]$AutoElevated
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($args.Count -eq 1 -and $args[0] -eq '--help') {
    Write-Output 'optimize-power-settings: Windows電源設定を最適化します。引数なし、または自昇格用の-AutoElevatedを受理します。'
    Write-Output '--help: この説明を表示して終了します。'
    exit 0
}
if ($args.Count -gt 0) {
    [Console]::Error.WriteLine('引数は指定しないか-AutoElevatedまたは--helpを指定してください。受理できない引数: ' + ($args -join ' '))
    exit 2
}

function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)] [string]$Description,
        [Parameter(Mandatory = $true)] [scriptblock]$ScriptBlock
    )
    & $ScriptBlock
    if ($LASTEXITCODE -ne 0) {
        throw ("{0} が失敗しました (exit={1})。次の操作: 管理者権限でoptimize-power-settingsを再実行し、再度失敗した場合は表示されたコマンドとエラーをhttps://github.com/ak110/dotfiles/issuesへ報告してください。" -f $Description, $LASTEXITCODE)
    }
}

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Invoke-SelfElevate {
    $arguments = @(
        '-NoProfile',
        '-ExecutionPolicy', 'Bypass',
        '-File', ('"{0}"' -f $PSCommandPath),
        '-AutoElevated'
    )
    $process = Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $arguments -Wait -PassThru
    return $process.ExitCode
}

function Get-RegistryValue {
    param(
        [Parameter(Mandatory = $true)] [string]$Path,
        [Parameter(Mandatory = $true)] [string]$Name
    )
    Get-ItemProperty -Path $Path -Name $Name -ErrorAction SilentlyContinue | Select-Object -ExpandProperty $Name
}

function Disable-FastStartup {
    $regPath = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power'
    $regName = 'HiberbootEnabled'
    $current = Get-RegistryValue -Path $regPath -Name $regName
    if ($current -eq 0) {
        Write-Host "HiberbootEnabled: 既に 0 のため変更なし"
    }
    else {
        Set-ItemProperty -Path $regPath -Name $regName -Value 0 -Type DWord
        Write-Host ("HiberbootEnabled: {0} -> 0 へ変更" -f $current)
    }

    Write-Host "powercfg /hibernate off を実行"
    Invoke-Native -Description 'powercfg /hibernate off' -ScriptBlock { & powercfg /hibernate off }
}

function Get-UsbSelectiveSuspendIndex {
    $subgroup = '2a737441-1930-4402-8d77-b2bebba308a3'
    $setting = '48e6b7a6-50f5-4782-a5d4-53bb8f07e226'
    # Windows PowerShell 5.1ではStopのまま標準エラーをリダイレクトすると最初の1行で止まるため、呼び出しの範囲だけContinueにする。
    # pyfltr: allow-comment(外部制約)
    $output = & { $ErrorActionPreference = 'Continue'; & powercfg /query SCHEME_CURRENT $subgroup $setting 2>&1 | Out-String }
    if ($LASTEXITCODE -ne 0) {
        throw ("powercfg /query が失敗しました (exit={0})。次の操作: 管理者権限の端末でpowercfg /queryを実行してエラーを確認し、optimize-power-settingsを再実行してください。" -f $LASTEXITCODE)
    }
    $matchList = [regex]::Matches($output, '0x([0-9a-fA-F]+)')
    return $matchList | ForEach-Object { [Convert]::ToInt32($_.Groups[1].Value, 16) }
}

function Disable-UsbSelectiveSuspend {
    $subgroup = '2a737441-1930-4402-8d77-b2bebba308a3'
    $setting = '48e6b7a6-50f5-4782-a5d4-53bb8f07e226'
    $values = @(Get-UsbSelectiveSuspendIndex)
    $allZero = ($values.Count -ge 2) -and ($values[-2] -eq 0) -and ($values[-1] -eq 0)
    if ($allZero) {
        Write-Host "USB selective suspend: AC・DC とも既に 0 のため変更なし"
    }
    else {
        Write-Host "USB selective suspend を AC・DC 両方 0 に設定"
        Invoke-Native -Description 'powercfg /setacvalueindex' -ScriptBlock {
            & powercfg /setacvalueindex SCHEME_CURRENT $subgroup $setting 0
        }
        Invoke-Native -Description 'powercfg /setdcvalueindex' -ScriptBlock {
            & powercfg /setdcvalueindex SCHEME_CURRENT $subgroup $setting 0
        }
        Invoke-Native -Description 'powercfg /SetActive' -ScriptBlock {
            & powercfg /SetActive SCHEME_CURRENT
        }
    }
}

function Disable-PerDeviceUsbPowerManagement {
    $writeCount = 0
    $failureCount = 0

    $usbEnumPath = 'HKLM:\SYSTEM\CurrentControlSet\Enum\USB'
    if (Test-Path $usbEnumPath) {
        Get-ChildItem -Path $usbEnumPath -Recurse -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.PSPath 'Device Parameters') } |
        ForEach-Object {
            $deviceName = $_.PSChildName
            $deviceParamsPath = Join-Path $_.PSPath 'Device Parameters'
            try {
                $current = Get-RegistryValue -Path $deviceParamsPath -Name 'SelectiveSuspendEnabled'
                if ($current -ne 0) {
                    Set-ItemProperty -Path $deviceParamsPath -Name 'SelectiveSuspendEnabled' -Value 0 -Type DWord
                    $writeCount++
                }
            }
            catch {
                $failureCount++
                Write-Host ("per-device USB power management: レジストリ書き込み失敗 ({0}): {1}。処理は継続します。次の操作: 表示されたUSBデバイスの権限を確認し、管理者権限でoptimize-power-settingsを再実行してください。" -f $deviceName, $_.Exception.Message)
            }
        }
    }

    try {
        $usbPnpDevices = Get-PnpDevice -Class 'USB' -ErrorAction SilentlyContinue
        $powerDevices = Get-CimInstance -Namespace 'root/wmi' -ClassName MSPower_DeviceEnable -ErrorAction SilentlyContinue
        foreach ($powerDevice in $powerDevices) {
            $matched = $usbPnpDevices |
            Where-Object { $powerDevice.InstanceName.StartsWith($_.InstanceId, [StringComparison]::OrdinalIgnoreCase) } |
            Select-Object -First 1
            if (-not $matched) {
                continue
            }
            try {
                if ($powerDevice.Enable -ne $false) {
                    $powerDevice.Enable = $false
                    Set-CimInstance -InputObject $powerDevice | Out-Null
                    $writeCount++
                }
            }
            catch {
                $failureCount++
                Write-Host ("per-device USB power management: WMI書き込み失敗 ({0}): {1}。処理は継続します。次の操作: 表示されたUSBデバイスの状態を確認し、管理者権限でoptimize-power-settingsを再実行してください。" -f $matched.FriendlyName, $_.Exception.Message)
            }
        }
    }
    catch {
        $failureCount++
        Write-Host ("per-device USB power management: WMI列挙失敗: {0}。処理は継続します。次の操作: 管理者権限の端末でGet-CimInstance -Namespace root/wmi -ClassName MSPower_DeviceEnableを実行して確認し、optimize-power-settingsを再実行してください。" -f $_.Exception.Message)
    }

    if ($writeCount -eq 0 -and $failureCount -eq 0) {
        Write-Host "per-device USB power management: 変更なし"
    }
    else {
        Write-Host ("per-device USB power management: 書き込み {0} 件" -f $writeCount)
        Write-Host ("per-device USB power management: 失敗 {0} 件" -f $failureCount)
        if ($failureCount -gt 0) {
            Write-Host "次の操作: 上記のデバイスごとの失敗理由を確認し、管理者権限でoptimize-power-settingsを再実行してください。"
        }
    }
}

function Show-CurrentState {
    Write-Host ""
    Write-Host "=== 適用後の状態 ==="

    $regPath = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power'
    $hiber = Get-RegistryValue -Path $regPath -Name 'HiberbootEnabled'
    Write-Host ("HiberbootEnabled = {0}" -f $hiber)

    Write-Host ""
    $perDeviceCount = @(Get-ChildItem -Path 'HKLM:\SYSTEM\CurrentControlSet\Enum\USB' -Recurse -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.PSPath 'Device Parameters') } |
        ForEach-Object {
            (Get-RegistryValue -Path (Join-Path $_.PSPath 'Device Parameters') -Name 'SelectiveSuspendEnabled') -eq 0
        } | Where-Object { $_ }).Count
    Write-Host ("per-device USB power management: SelectiveSuspendEnabled=0 のデバイス数 = {0}" -f $perDeviceCount)

    Write-Host ""
    Write-Host "USB selective suspend (SCHEME_CURRENT):"
    Invoke-Native -Description 'powercfg /query (確認用)' -ScriptBlock {
        & powercfg /query SCHEME_CURRENT 2a737441-1930-4402-8d77-b2bebba308a3 48e6b7a6-50f5-4782-a5d4-53bb8f07e226
    }
}

if (-not (Test-IsAdministrator)) {
    Write-Host "管理者権限が必要です。UAC で再起動します。電源設定を変更する場合はUACを承認してください。キャンセルした場合は変更せず、管理者権限の端末からoptimize-power-settingsを再実行できます。"
    exit (Invoke-SelfElevate)
}

try {
    Write-Host "optimize-power-settings: Windows 電源設定を最適化します。"
    Write-Host ""

    Disable-FastStartup
    Write-Host ""
    Disable-UsbSelectiveSuspend
    Disable-PerDeviceUsbPowerManagement
    Show-CurrentState

    Write-Host ""
    Write-Host "optimize-power-settings: 完了しました。"
}
catch {
    if ($AutoElevated) {
        Write-Host $_
    }
    throw
}
finally {
    if ($AutoElevated) {
        Read-Host -Prompt 'Enter キーを押して終了'
    }
}
