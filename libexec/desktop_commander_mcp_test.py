import json
import os
import pathlib
import shutil
import subprocess

import pytest

_POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")
_HELPER = pathlib.Path(__file__).with_name("desktop_commander_mcp.ps1")

# タスク2つのうちBridgeだけが動いており、その子孫（101→102→103）と無関係のプロセス（201）、  pyfltr: allow-comment
# 親のPIDを再利用した後に生まれたのではない古いプロセス（104）、PIDを再利用された子孫（105）を並べる。  pyfltr: allow-comment
_FIXTURE = r"""
$ErrorActionPreference = 'Stop'
. '__HELPER__'
$script:log = [System.Collections.Generic.List[string]]::new()
$base = [DateTime]'2026-12-13T01:00:00Z'
function New-FakeTask([string]$Name, [int[]]$Engines, [bool]$Enabled) {
    $task = [pscustomobject]@{ Name = $Name; Engines = $Engines; Enabled = $Enabled }
    $task | Add-Member ScriptMethod GetInstances {
        param($flags)
        @($this.Engines | ForEach-Object { [pscustomobject]@{ EnginePID = $_ } })
    }
    $task | Add-Member ScriptMethod Stop { param($flags) $script:log.Add("stop-task $($this.Name)") }
    $task | Add-Member ScriptMethod Run { param($value) $script:log.Add("run-task $($this.Name)") }
    $task
}
$script:tasks = @{
    DesktopCommanderBridge = New-FakeTask 'DesktopCommanderBridge' @(101) $true
    McpAuthProxy = New-FakeTask 'McpAuthProxy' @() ($env:PROXY_ENABLED -eq '1')
}
function Get-DesktopCommanderMcpTaskFolder {
    $folder = [pscustomobject]@{}
    $folder | Add-Member ScriptMethod GetTask {
        param($name)
        if (-not $script:tasks.ContainsKey($name)) { throw 'not found' }
        $script:tasks[$name]
    }
    $folder
}
function Get-CimInstance {
    @(
        [pscustomobject]@{ ProcessId = 101; ParentProcessId = 1; CreationDate = $base }
        [pscustomobject]@{ ProcessId = 102; ParentProcessId = 101; CreationDate = $base.AddSeconds(1) }
        [pscustomobject]@{ ProcessId = 103; ParentProcessId = 102; CreationDate = $base.AddSeconds(2) }
        [pscustomobject]@{ ProcessId = 104; ParentProcessId = 101; CreationDate = $base.AddSeconds(-5) }
        [pscustomobject]@{ ProcessId = 105; ParentProcessId = 102; CreationDate = $base.AddSeconds(3) }
        [pscustomobject]@{ ProcessId = 201; ParentProcessId = 1; CreationDate = $base }
    )
}
function Get-Process {
    [CmdletBinding()] param([int]$Id)
    $offset = @{ 101 = 0; 102 = 1; 103 = 2; 104 = -5; 105 = 60; 201 = 0 }[$Id]
    $process = [pscustomobject]@{ Id = $Id; StartTime = $base.AddSeconds($offset) }
    $process | Add-Member ScriptMethod WaitForExit { param($timeout) $true }
    $process
}
function Stop-Process { [CmdletBinding()] param([int]$Id, [switch]$Force) $script:log.Add("kill $Id") }
"""


def _run(tmp_path: pathlib.Path, command: str, *, proxy_enabled: bool = True) -> tuple[list[str], list[str]]:
    script = tmp_path / "case.ps1"
    body = _FIXTURE.replace("__HELPER__", str(_HELPER).replace("'", "''"))
    script.write_text(
        body + f"$result = @({command})\n"
        "[pscustomobject]@{ Result = @($result); Log = @($script:log) } | ConvertTo-Json -Compress\n",
        encoding="utf-8-sig",
    )
    assert _POWERSHELL is not None
    result = subprocess.run(
        [_POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script)],
        env={**os.environ, "LOCALAPPDATA": str(tmp_path), "PROXY_ENABLED": "1" if proxy_enabled else "0"},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout)
    return list(data["Result"] or []), list(data["Log"] or [])


def _marker(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "dotfiles" / "update-stopped" / "desktop-commander-mcp"


@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_stop_kills_only_the_running_task_tree_and_leaves_marker(tmp_path: pathlib.Path) -> None:
    stopped, log = _run(tmp_path, "Invoke-DesktopCommanderMcpStop")
    assert stopped == ["DesktopCommanderBridge"]
    assert log[0] == "stop-task DesktopCommanderBridge"
    # 104は親より先に生まれた別のプロセス、105はPIDを再利用されたプロセス、201は無関係なため止めない。  pyfltr: allow-comment
    assert sorted(log[1:]) == ["kill 101", "kill 102", "kill 103"]
    assert _marker(tmp_path).is_file()


@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
@pytest.mark.parametrize("proxy_enabled", [True, False])
def test_start_runs_enabled_tasks_only_after_stop(tmp_path: pathlib.Path, proxy_enabled: bool) -> None:
    started, log = _run(tmp_path, "Invoke-DesktopCommanderMcpStart")
    assert (started, log) == ([], [])
    started, log = _run(
        tmp_path, "Invoke-DesktopCommanderMcpStop | Out-Null; Invoke-DesktopCommanderMcpStart", proxy_enabled=proxy_enabled
    )
    expected = ["DesktopCommanderBridge", "McpAuthProxy"] if proxy_enabled else ["DesktopCommanderBridge"]
    assert started == expected
    assert [entry for entry in log if entry.startswith("run-task")] == [f"run-task {name}" for name in expected]
    assert not _marker(tmp_path).exists()
