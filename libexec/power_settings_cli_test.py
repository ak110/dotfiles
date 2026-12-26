import os
import shutil
import subprocess
from pathlib import Path

import pytest

_POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
pytestmark = [pytest.mark.linux_vm, pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実機を要する")]


@pytest.mark.parametrize("name", ["keep-awake.ps1", "optimize-power-settings.ps1"])
@pytest.mark.parametrize("args,code", [(["--help"], 0), (["--check"], 2), (["--unknown"], 2), (["extra"], 2)])
def test_public_power_input(name: str, args: list[str], code: int) -> None:
    assert _POWERSHELL is not None
    result = subprocess.run(
        [_POWERSHELL, "-NoProfile", "-File", str(Path(__file__).with_name(name)), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == code, result.stderr
    assert result.stdout if code == 0 else result.stderr


@pytest.mark.parametrize(
    "name,args,elevated",
    [
        ("keep-awake.ps1", [], False),
        ("optimize-power-settings.ps1", [], False),
        ("optimize-power-settings.ps1", ["-AutoElevated"], True),
    ],
)
def test_valid_power_input_reaches_body(tmp_path: Path, name: str, args: list[str], elevated: bool) -> None:
    assert _POWERSHELL is not None
    source = Path(__file__).with_name(name).read_text(encoding="utf-8-sig")
    boundary = "Add-Type -TypeDefinition" if name == "keep-awake.ps1" else "function Invoke-Native"
    prefix, found, _ = source.partition(boundary)
    assert found
    marker = "Write-Output 'BODY'\n"
    if name == "optimize-power-settings.ps1":
        marker += "Write-Output ([bool]$AutoElevated)\n"
    script = tmp_path / name
    script.write_bytes((prefix + marker).replace("\n", "\r\n").encode("utf-8-sig"))
    result = subprocess.run(
        [_POWERSHELL, "-NoProfile", "-File", str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == (["BODY", str(elevated)] if name == "optimize-power-settings.ps1" else ["BODY"])


@pytest.mark.parametrize("fails", [False, True])
def test_power_settings_finish_for_devices_without_the_value(tmp_path: Path, fails: bool) -> None:
    assert _POWERSHELL is not None
    source = Path(__file__).with_name("optimize-power-settings.ps1").read_text(encoding="utf-8-sig")
    stubs = """
$script:registry = @{ 'dev1/Device Parameters' = 1; 'dev3/Device Parameters' = 0 }
function Test-IsAdministrator { $true }
function Test-Path { $true }
function Get-ChildItem { foreach ($name in 'dev1', 'dev2', 'dev3') {
    [pscustomobject]@{ PSPath = $name; PSChildName = $name } } }
function Get-ItemProperty { param($Path, $Name, $ErrorAction) $key = $Path -replace '\\\\', '/'
    if ($script:registry.ContainsKey($key)) { [pscustomobject]@{ $Name = $script:registry[$key] } } }
function Set-ItemProperty { param($Path, $Name, $Value, $Type) $key = $Path -replace '\\\\', '/'
    if ($env:FAILS -and $key -like 'dev2*') { throw 'denied' }
    $script:registry[$key] = $Value }
function Get-PnpDevice {}
function Get-CimInstance {}
function powercfg { $global:LASTEXITCODE = 0; '0x00000000'; '0x00000000' }
"""
    prefix, found, body = source.partition("if (-not (Test-IsAdministrator)) {")
    assert found
    script = tmp_path / "power.ps1"
    script.write_bytes((prefix + stubs + found + body).encode("utf-8-sig"))
    result = subprocess.run(
        [_POWERSHELL, "-NoProfile", "-File", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "FAILS": "1" if fails else ""},
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert f"書き込み {1 if fails else 2} 件" in result.stdout
    assert ("書き込み失敗 (dev2): denied" in result.stdout) == fails
    assert f"のデバイス数 = {2 if fails else 3}" in result.stdout


@pytest.mark.windows
@pytest.mark.parametrize("current", ["", "0x00000000", "0x00000000\n0x00000000"])
def test_usb_suspend_is_set_unless_both_values_are_zero(tmp_path: Path, current: str) -> None:
    stubs = """
function powercfg { $global:LASTEXITCODE = 0; if ($args[0] -eq '/query') { $env:CURRENT } else { "$($args[0]) called" } }
Disable-UsbSelectiveSuspend
"""
    result = _run_functions(tmp_path / "power.ps1", stubs, {"CURRENT": current})
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert ("/setacvalueindex called" in result.stdout) is ("\n" not in current)


@pytest.mark.windows
def test_elevation_keeps_a_script_path_with_spaces_as_one_argument(tmp_path: Path) -> None:
    script = tmp_path / "with space" / "power.ps1"
    script.parent.mkdir()
    stubs = """
function Start-Process { param($FilePath, $Verb, $ArgumentList, [switch]$Wait, [switch]$PassThru)
    Write-Host ($ArgumentList -join ' '); [pscustomobject]@{ ExitCode = 0 } }
$null = Invoke-SelfElevate
"""
    result = _run_functions(script, stubs, {})
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert f'-File "{script}" -AutoElevated' in result.stdout


@pytest.mark.windows
@pytest.mark.parametrize(("child", "code"), [("", 0), ("throw 'child failed'", 1), ("exit 7", 7)])
def test_elevation_returns_the_exit_code_after_the_child_ends(tmp_path: Path, child: str, code: int) -> None:
    assert _POWERSHELL is not None
    source = Path(__file__).with_name("optimize-power-settings.ps1")
    prefix, found, body = source.read_text(encoding="utf-8-sig").partition("if (-not (Test-IsAdministrator)) {")
    assert found
    # UACの代わりに、同じ引数の子プロセスを昇格なしで起動する。 pyfltr: allow-comment(外部制約)
    stubs = f"""
function Test-IsAdministrator {{ $AutoElevated }}
function Start-Process {{ param($FilePath, $Verb, $ArgumentList, [switch]$Wait, [switch]$PassThru)
    Microsoft.PowerShell.Management\\Start-Process -FilePath $env:CHILD_SHELL -ArgumentList $ArgumentList -NoNewWindow `
        -Wait:$Wait -PassThru:$PassThru }}
function Read-Host {{ Write-Host 'PROMPT' }}
function Disable-FastStartup {{ Start-Sleep -Milliseconds 300; Set-Content -Path $env:CHILD_DONE -Value 'done'; {child} }}
function Disable-UsbSelectiveSuspend {{}}
function Disable-PerDeviceUsbPowerManagement {{}}
function Show-CurrentState {{}}
"""
    script = tmp_path / "with space" / "libexec" / source.name
    script.parent.mkdir(parents=True)
    script.write_bytes((prefix + stubs + found + body).encode("utf-8-sig"))
    command = [_POWERSHELL, "-NoProfile", "-File", str(script)]
    if os.name == "nt":
        entry = script.parents[1] / "bin" / "optimize-power-settings.cmd"
        entry.parent.mkdir()
        shutil.copyfile(source.parents[1] / "bin" / entry.name, entry)
        command = [str(entry)]
    done = tmp_path / "done"
    result = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "CHILD_SHELL": _POWERSHELL, "CHILD_DONE": str(done)},
        check=False,
        timeout=30,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    assert done.exists()
    before_prompt, prompted, _ = result.stdout.partition("PROMPT")
    assert prompted and ("child failed" in before_prompt) is (code == 1)


def _run_functions(script: Path, body: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert _POWERSHELL is not None
    source = Path(__file__).with_name("optimize-power-settings.ps1").read_text(encoding="utf-8-sig")
    prefix, found, _ = source.partition("if (-not (Test-IsAdministrator)) {")
    assert found
    script.write_bytes((prefix + body).encode("utf-8-sig"))
    return subprocess.run(
        [_POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **env},
        check=False,
        timeout=30,
    )
