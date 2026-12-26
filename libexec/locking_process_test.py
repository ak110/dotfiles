import json
import pathlib
import shutil
import subprocess
from collections.abc import Callable

import pytest

_POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")


def _run(script: pathlib.Path, environment: dict[str, str]) -> object:
    environment["USERPROFILE"] = str(script.parent)
    result = subprocess.run(
        [str(_POWERSHELL), "-NoProfile", "-File", str(script)],
        env=environment,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.linux_vm
@pytest.mark.parametrize("mode", ["gone", "current", "reused"])
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_media_stop_uses_current_generation_and_accepts_disappearance(
    tmp_path: pathlib.Path, mode: str, host_environ: Callable[[], dict[str, str]]
) -> None:
    script = tmp_path / "stop.ps1"
    helper = pathlib.Path(__file__).with_name("locking_process.ps1")
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        + f". '{str(helper).replace(chr(39), chr(39) * 2)}'\n"
        + f"$mode = '{mode}'\n"
        + """
$script:killed = @()
$date = [DateTime]'2026-11-14T01:02:03.123456Z'
function Get-Process {
    [CmdletBinding()]
    param([int]$Id)
    if ($mode -eq 'gone') { return $null }
    $start = if ($mode -eq 'reused') { $date.AddSeconds(1) } else { $date.AddTicks(9) }
    $process = [pscustomobject]@{ Id=$Id; Handle=1; HasExited=$false; StartTime=$start }
    $process | Add-Member ScriptMethod Kill { $script:killed += $this.Id; $this.HasExited=$true }
    $process | Add-Member ScriptMethod WaitForExit { param($Timeout) return $this.HasExited }
    $process | Add-Member ScriptMethod Dispose { }
    return $process
}
$target = [pscustomobject]@{ProcessId=101; IsMediaRemote=$true; CreationDate=$date}
$failed = $false
try { Invoke-PytoolsMediaRemoteStop -Processes @($target) } catch { $failed = $true }
[pscustomobject]@{ Killed=@($script:killed); Failed=$failed } | ConvertTo-Json -Compress
""",
        encoding="utf-8-sig",
    )
    actual = _run(script, host_environ())
    assert actual == {"Killed": [101] if mode == "current" else [], "Failed": mode == "reused"}


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_only_resident_media_remote_is_stopped(tmp_path: pathlib.Path, host_environ: Callable[[], dict[str, str]]) -> None:
    media = r"C:\Users\a b\.local\bin\dotfiles-media-remote.exe"
    python = r"C:\uv\python\python.exe"
    editor = r"C:\Windows\notepad.exe"
    commands = {
        1: (media, f'"{media}" serve'),
        2: (python, f'"{python}" "{media}" serve'),
        3: (r"C:\uv\tools\pytools\Scripts\pythonw.exe", "pythonw.exe -m pytools.media_remote serve --port 1"),
        4: (media, f'"{media}"'),
        5: (python, f'"{python}" "{media}"'),
        6: (python, "python.exe -m pytools.media_remote"),
        11: (editor, "notepad.exe pytools.media_remote.txt"),
        12: (editor, f'"{editor}" "{media}"'),
        13: (r"C:\pwsh.exe", f'pwsh.exe -Command Get-Item "{media}"'),
        14: (python, "python.exe edit.py -m pytools.media_remote serve"),
        15: (media, f'"{media}" url'),
        16: (python, f'"{python}" "{media}" url'),
        17: (python, "python.exe -m pytools.media_remote doctor"),
    }
    processes = [{"ProcessId": pid, "ExecutablePath": exe, "CommandLine": line} for pid, (exe, line) in commands.items()]
    inventory = tmp_path / "processes.json"
    inventory.write_text(json.dumps(processes), encoding="utf-8")
    helper = pathlib.Path(__file__).with_name("locking_process.ps1")
    script = tmp_path / "select.ps1"
    script.write_text(
        "Set-StrictMode -Version Latest\n$ErrorActionPreference = 'Stop'\n"
        + f"$mediaRemoteBin = '{media}'\n"
        + f". '{str(helper).replace(chr(39), chr(39) * 2)}'\n"
        + f"$inventory = '{str(inventory).replace(chr(39), chr(39) * 2)}'\n"
        + """
$script:killed = @()
$date = [DateTime]'2026-11-14T01:02:03Z'
function Get-CimInstance {
    [CmdletBinding()]
    param([string]$ClassName, [int]$OperationTimeoutSec)
    foreach ($item in (Get-Content -LiteralPath $inventory -Raw -Encoding UTF8 | ConvertFrom-Json)) {
        $item | Select-Object *, @{Name='CreationDate'; Expression={ $date }}
    }
}
function Get-Process {
    [CmdletBinding()]
    param([int]$Id)
    $process = [pscustomobject]@{ Id=$Id; Handle=1; HasExited=$false; StartTime=$date }
    $process | Add-Member ScriptMethod Kill { $script:killed += $this.Id; $this.HasExited=$true }
    $process | Add-Member ScriptMethod WaitForExit { param($Timeout) return $this.HasExited }
    $process | Add-Member ScriptMethod Dispose { }
    return $process
}
$targets = @(Get-PytoolsEnvLockingProcess -Directory 'C:\none' | Where-Object { $_.IsMediaRemote })
Invoke-PytoolsMediaRemoteStop -Processes $targets
ConvertTo-Json -Compress -InputObject @($script:killed)
""",
        encoding="utf-8-sig",
    )
    assert _run(script, host_environ()) == [1, 2, 3, 4, 5, 6]
