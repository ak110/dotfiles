import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

_POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")
_HELPER = pathlib.Path(__file__).with_name("desktop_commander_mcp.ps1")

# タスク2つのうちBridgeだけが動いており、その子孫（101→102→103）と無関係のプロセス（201）、  pyfltr: allow-comment
# 親のPIDを再利用した後に生まれたのではない古いプロセス（104）、PIDを再利用された子孫（105）を並べる。  pyfltr: allow-comment
_FIXTURE = r"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. '__HELPER__'
function Get-DesktopCommanderMcpPython { $env:TEST_PYTHON }
$DesktopCommanderMcpWaitSeconds = 0
$script:bridgeOwner = 103
$script:missingCreation = $false
$script:missingStart = $false
$script:stuck = $false
$script:log = [System.Collections.Generic.List[string]]::new()
$base = [DateTime]'2026-12-13T01:00:00Z'
function New-FakeTask([string]$Name, [int[]]$Engines, [bool]$Enabled) {
    $arguments = if ($Name -eq 'DesktopCommanderBridge') {
        '-m pytools.desktop_commander_mcp bridge --node "C:\P Q\node.exe" --supergateway C:\sg.js --desktop-commander C:\dc.js'
    } else { '-m pytools.desktop_commander_mcp proxy' }
    $action = [pscustomobject]@{
        Type = 0
        Path = 'C:\tools\pytools\Scripts\pythonw.exe'
        Arguments = $arguments
    }
    $task = [pscustomobject]@{
        Name = $Name
        Engines = $Engines
        Enabled = $Enabled
        Definition = [pscustomobject]@{ Actions = @($action); Principal = [pscustomobject]@{ UserId = $env:USERNAME } }
    }
    $task | Add-Member ScriptMethod GetInstances {
        param($flags)
        @($this.Engines | ForEach-Object { [pscustomobject]@{ EnginePID = $_ } })
    }
    $task | Add-Member ScriptMethod Stop {
        param($flags)
        $path = Join-Path $env:LOCALAPPDATA "dotfiles/update-stopped/$($this.Name)"
        $script:log.Add("stop-task $($this.Name) marker=$(Test-Path -LiteralPath $path)")
        $this.Engines = @()
    }
    $task | Add-Member ScriptMethod Run {
        param($value)
        $script:log.Add("run-task $($this.Name)")
        $this.Engines = @(if ($this.Name -eq 'McpAuthProxy') { 201 } else { 101 })
    }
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
    $created = if (-not $script:missingCreation) { $base.AddSeconds(1) }
    @(
        [pscustomobject]@{ ProcessId = 101; ParentProcessId = 1; CreationDate = $base }
        [pscustomobject]@{ ProcessId = 102; ParentProcessId = 101; CreationDate = $created }
        [pscustomobject]@{ ProcessId = 103; ParentProcessId = 102; CreationDate = $base.AddSeconds(2) }
        [pscustomobject]@{ ProcessId = 104; ParentProcessId = 101; CreationDate = $base.AddSeconds(-5) }
        [pscustomobject]@{ ProcessId = 105; ParentProcessId = 102; CreationDate = $base.AddSeconds(3) }
        [pscustomobject]@{ ProcessId = 106; ParentProcessId = 101; CreationDate = $base.AddSeconds(4) }
        [pscustomobject]@{ ProcessId = 201; ParentProcessId = 1; CreationDate = $base }
    )
}
function Get-Process {
    [CmdletBinding()] param([int]$Id)
    if ($Id -eq 106) { return }
    $offset = @{ 101 = 0; 102 = 1; 103 = 2; 104 = -5; 105 = 60; 201 = 0 }[$Id]
    $process = [pscustomobject]@{ Id = $Id; StartTime = $base.AddSeconds($offset) }
    if ($script:missingStart -and $Id -eq 102) { $process.StartTime = $null }
    $process | Add-Member NoteProperty Handle 1
    $process | Add-Member NoteProperty HasExited $false
    $process | Add-Member ScriptMethod Kill { $script:log.Add("kill $($this.Id)") }
    $process | Add-Member ScriptMethod WaitForExit { param($timeout) -not ($script:stuck -and $this.Id -eq 102) }
    $process | Add-Member ScriptMethod Dispose {}
    $process
}
function Get-NetTCPConnection {
    if ($script:bridgeOwner -eq 0) {
        $script:bridgeOwner = 103
        return
    }
    [pscustomobject]@{ LocalAddress = '127.0.0.1'; LocalPort = 8010; OwningProcess = $script:bridgeOwner }
    [pscustomobject]@{ LocalAddress = '127.0.0.1'; LocalPort = 8020; OwningProcess = 201 }
}
function Stop-Process { [CmdletBinding()] param([int]$Id, [switch]$Force) $script:log.Add("kill $Id") }
"""


def _run(tmp_path: pathlib.Path, command: str, *, proxy_enabled: bool = True) -> tuple[list[str | bool], list[str]]:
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
        env={
            **os.environ,
            "LOCALAPPDATA": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "MCP_PROXY_CONF": str(tmp_path / "conf"),
            "TEST_PYTHON": sys.executable,
            "PROXY_ENABLED": "1" if proxy_enabled else "0",
        },
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout)
    return list(data["Result"] or []), list(data["Log"] or [])


def _marker(tmp_path: pathlib.Path, name: str = "DesktopCommanderBridge") -> pathlib.Path:
    return tmp_path / "dotfiles" / "update-stopped" / name


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_stop_kills_only_the_running_task_tree_and_leaves_marker(tmp_path: pathlib.Path) -> None:
    stopped, log = _run(tmp_path, "Invoke-DesktopCommanderMcpStop")
    assert stopped == ["DesktopCommanderBridge"]
    assert log[0] == "stop-task DesktopCommanderBridge marker=True"
    # 104は親より先に生まれた別のプロセス、105はPIDを再利用されたプロセス、201は無関係なため止めない。  pyfltr: allow-comment
    assert sorted(log[1:]) == ["kill 101", "kill 102", "kill 103"]
    assert _marker(tmp_path).is_file()


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
@pytest.mark.parametrize("proxy_enabled", [True, False])
def test_start_runs_enabled_tasks_only_after_stop(tmp_path: pathlib.Path, proxy_enabled: bool) -> None:
    started, log = _run(tmp_path, "Invoke-DesktopCommanderMcpStart")
    assert (started, log) == ([], [])
    started, log = _run(
        tmp_path, "Invoke-DesktopCommanderMcpStop | Out-Null; Invoke-DesktopCommanderMcpStart", proxy_enabled=proxy_enabled
    )
    assert started == ["DesktopCommanderBridge"]
    assert [entry for entry in log if entry.startswith("run-task")] == ["run-task DesktopCommanderBridge"]
    assert not _marker(tmp_path).exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
@pytest.mark.parametrize("condition", ["missingStart", "missingCreation", "stuck"])
def test_stop_reports_one_failure_and_still_stops_proxy(tmp_path: pathlib.Path, condition: str) -> None:
    stopped, log = _run(
        tmp_path,
        f"$script:{condition} = $true; $tasks.McpAuthProxy.Engines = @(201); "
        "$issues = [System.Collections.Generic.List[string]]::new(); Invoke-DesktopCommanderMcpStop -Errors $issues; "
        "if ($issues.Count -ne 1 -or $issues[0] -notmatch 'DesktopCommanderBridge.*102') { throw 'failure' }",
    )
    assert stopped == ["McpAuthProxy"]
    assert _marker(tmp_path, "McpAuthProxy").exists()
    assert _marker(tmp_path).exists() == (condition == "stuck")
    if condition != "stuck":
        assert log == ["stop-task McpAuthProxy marker=True", "kill 201"]


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_legacy_marker_migrates_and_foreign_listener_does_not_clear_marker(tmp_path: pathlib.Path) -> None:
    legacy = _marker(tmp_path, "desktop-commander-mcp")
    legacy.parent.mkdir(parents=True)
    legacy.touch()
    result, log = _run(
        tmp_path,
        "$script:bridgeOwner = 201; try { Invoke-DesktopCommanderMcpStart } "
        "catch { if ($_ -notmatch 'DesktopCommanderBridge') { throw }; 'failed' }",
    )
    assert result == ["McpAuthProxy", "failed"]
    assert log == ["run-task McpAuthProxy"]
    assert _marker(tmp_path).exists()
    assert not _marker(tmp_path, "McpAuthProxy").exists()
    assert not legacy.exists()
    assert _run(tmp_path, "$script:bridgeOwner = 0; $DesktopCommanderMcpWaitSeconds = 5; Invoke-DesktopCommanderMcpStart") == (
        ["DesktopCommanderBridge"],
        [],
    )
    assert not _marker(tmp_path).exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_disabled_task_is_not_started(tmp_path: pathlib.Path) -> None:
    marker = _marker(tmp_path, "McpAuthProxy")
    marker.parent.mkdir(parents=True)
    marker.touch()
    assert _run(tmp_path, "Invoke-DesktopCommanderMcpStart", proxy_enabled=False) == ([], [])
    assert marker.exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_unrelated_actions_are_never_stopped_or_started(tmp_path: pathlib.Path) -> None:
    marker = _marker(tmp_path, "McpAuthProxy")
    marker.parent.mkdir(parents=True)
    marker.touch()
    result, log = _run(
        tmp_path,
        r"""
        $tasks.DesktopCommanderBridge.Definition.Actions[0].Arguments = '-m pytools.desktop_commander_mcp_other bridge'
        $tasks.McpAuthProxy.Definition.Actions[0].Path = 'C:\others\pythonw.exe'
        $issues = [System.Collections.Generic.List[string]]::new()
        Invoke-DesktopCommanderMcpStop -Errors $issues
        Invoke-DesktopCommanderMcpStart -Errors $issues
        """,
    )
    assert (result, log) == ([], [])
    assert not _marker(tmp_path).exists()
    assert marker.exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_ready_requires_both_new_actions_and_their_own_listeners(tmp_path: pathlib.Path) -> None:
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "store.json").write_text('{"access": {}}', encoding="utf-8")
    for name in ("master_bearer", "cookie_secret"):
        (conf / name).write_text("fixture", encoding="utf-8")
    result, log = _run(
        tmp_path,
        r"""
        Test-DesktopCommanderMcpReady
        $tasks.McpAuthProxy.Engines = @(201)
        Test-DesktopCommanderMcpReady
        $script:bridgeOwner = 201
        Test-DesktopCommanderMcpReady
        $script:bridgeOwner = 103
        $proxy = $tasks.McpAuthProxy.Definition
        $proxy.Actions += $proxy.Actions
        Test-DesktopCommanderMcpReady
        $proxy.Actions = @($proxy.Actions[0])
        $proxy.Actions[0].Arguments = '-m pytools.desktop_commander_mcp bridge'
        Test-DesktopCommanderMcpReady
        $proxy.Actions[0].Path = 'C:\Python313\pythonw.exe'
        $proxy.Actions[0].Arguments = '"' + $env:USERPROFILE + '\services\mcp-auth-proxy\run_proxy.pyw"'
        Test-DesktopCommanderMcpReady
        $DesktopCommanderMcpTaskNames = @('McpAuthProxy')
        Invoke-DesktopCommanderMcpStop
        Invoke-DesktopCommanderMcpStart
        """,
    )
    assert result == [False, True, False, False, False, False, "McpAuthProxy", "McpAuthProxy"]
    assert log == ["stop-task McpAuthProxy marker=True", "kill 201", "run-task McpAuthProxy"]


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
@pytest.mark.parametrize("legacy_task", [True, False])
@pytest.mark.parametrize("store", [None, "", "{", "[]", '\ufeff{"access": {}}', '{"access": {},}', "{}"])
def test_missing_migration_credentials_block_only_proxy(tmp_path: pathlib.Path, legacy_task: bool, store: str | None) -> None:
    marker = _marker(tmp_path, "McpAuthProxy")
    marker.parent.mkdir(parents=True)
    marker.touch()
    if legacy_task:
        setup = r"""
        $action = $tasks.McpAuthProxy.Definition.Actions[0]
        $action.Path = 'C:\Python313\pythonw.exe'
        $action.Arguments = "$env:USERPROFILE\services\mcp-auth-proxy\run_proxy.pyw"
        """
        conf = tmp_path / "conf"
        missing = "cookie_secret"
    else:
        setup = "Remove-Item Env:MCP_PROXY_CONF"
        (tmp_path / "services" / "mcp-auth-proxy").mkdir(parents=True)
        conf = tmp_path / ".config" / "mcp-auth-proxy"
        missing = "master_bearer"
    conf.mkdir(parents=True)
    if store != "{}":
        missing = "store.json"
    if store is not None:
        (conf / "store.json").write_text(store, encoding="utf-8")
    for name in ("master_bearer", "cookie_secret"):
        (conf / name).write_text("  " if name == missing else "fixture", encoding="utf-8")
    result, log = _run(
        tmp_path,
        setup
        + r"""
        $tasks.McpAuthProxy.Engines = @(201)
        $issues = [System.Collections.Generic.List[string]]::new()
        Invoke-DesktopCommanderMcpStop -Errors $issues
        $tasks.McpAuthProxy.Engines = @()
        Invoke-DesktopCommanderMcpStart -Errors $issues
        if ($issues.Count -ne 2 -or ($issues -notmatch 'McpAuthProxy') -or ($issues -match 'fixture')) { throw 'failure' }
        """,
    )
    assert result == ["DesktopCommanderBridge", "DesktopCommanderBridge"]
    saved = conf / "store.json"
    assert (saved.read_text(encoding="utf-8") if saved.exists() else None) == store
    assert all("McpAuthProxy" not in line and line != "kill 201" for line in log)
    assert marker.exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell実行体が必要")
def test_private_runtime_is_managed_only_under_local_appdata(tmp_path: pathlib.Path) -> None:
    from pytools._internal import setup_desktop_commander_mcp as setup

    root = tmp_path / "dotfiles" / "mcp" / ("a" * 20)
    definitions = setup._desired_tasks(root / "node.exe", root / "sg.js", root / "dc.js", root / "pythonw.exe")
    script = []
    for name, task in definitions.items():
        action = f"$tasks.{name}.Definition.Actions[0]"
        script.append(f"{action}.Path = '{task['Execute']}'; {action}.Arguments = '{task['Arguments']}'")
    script.extend(
        [
            "Test-DesktopCommanderMcpDefinition $tasks.DesktopCommanderBridge DesktopCommanderBridge",
            "Test-DesktopCommanderMcpDefinition $tasks.McpAuthProxy McpAuthProxy",
            "$tasks.McpAuthProxy.Definition.Actions[0].Path = 'elsewhere/pythonw.exe'",
            "Test-DesktopCommanderMcpDefinition $tasks.McpAuthProxy McpAuthProxy",
        ]
    )
    assert _run(tmp_path, "; ".join(script))[0] == [True, True, False]
