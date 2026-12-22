import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import psutil
import pytest
from agent_toolkit._testing import helpers

pytestmark = [
    pytest.mark.windows,
    pytest.mark.skipif(os.name != "nt", reason="Windowsタスクスケジューラ用"),
    pytest.mark.real_host,
    pytest.mark.timeout(90),
]

_WORKER = """
import os, socket, subprocess, sys, time
from pathlib import Path

name = sys.argv[1]
root = Path(__file__).parent
done = root / 'done'
if len(sys.argv) == 2:
    subprocess.run([sys.executable, '-I', '-S', __file__, name, 'listen'], timeout=120, check=True)
elif not done.exists():
    port_file = root / name
    port = int(port_file.read_text()) if port_file.exists() else 0
    with socket.socket() as server:
        server.bind(('127.0.0.1', port))
        server.listen()
        server.settimeout(0.1)
        if not port:
            tmp = port_file.with_suffix('.tmp')
            tmp.write_text(str(server.getsockname()[1]))
            tmp.replace(port_file)
        deadline = time.monotonic() + 120
        while not done.exists() and time.monotonic() < deadline:
            try:
                client, _ = server.accept()
            except TimeoutError:
                continue
            with client:
                client.settimeout(2)
                try:
                    client.recv(1)
                    client.sendall(f'{name} {os.getppid()} {os.getpid()}'.encode())
                except OSError:
                    continue
"""

_SETUP = r"""
$scheduler = New-Object -ComObject Schedule.Service
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
foreach ($name in $Names) {
    $definition = $scheduler.NewTask(0)
    $definition.Settings.DisallowStartIfOnBatteries = $false
    $definition.Settings.StopIfGoingOnBatteries = $false
    $definition.Settings.ExecutionTimeLimit = 'PT2M'
    $action = $definition.Actions.Create(0)
    $action.Path = $Python
    $action.Arguments = '-I -S "' + $Worker + '" ' + $name
    $task = $folder.RegisterTaskDefinition($name, $definition, 2, $null, $null, 3, $null)
    if (-not $ColdStart -or $name -eq $Names[2]) { [void]$task.Run($null) }
}
"""

_DEFINITION = r"""
function Test-DesktopCommanderMcpDefinition {
    param($Task, $Name)
    if ($Name -cnotin $script:Names -or $Task.Name -cne $Name -or $Task.Path -cne ('\' + $Name)) { return $false }
    $definition = $Task.Definition
    if ($definition.Actions.Count -ne 1 -or $definition.Triggers.Count -ne 0) { return $false }
    $action = $definition.Actions.Item(1)
    return ($action.Type -eq 0 -and $action.Path -eq $script:Python -and
        $action.Arguments -ceq ('-I -S "' + $script:Worker + '" ' + $Name))
}
"""

_CLEANUP = r"""
$scheduler = New-Object -ComObject Schedule.Service
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
$failures = @()
foreach ($task in $folder.GetTasks(1)) {
    if ($task.Name -notin $Names) { continue }
    if (-not (Test-DesktopCommanderMcpDefinition $task $task.Name)) {
        $failures += "Unexpected action: $($task.Name)"
        continue
    }
    try {
        if ($task.GetInstances(0).Count) { $task.Stop(0) }
    } catch { $failures += $_ }
    try { $folder.DeleteTask($task.Name, 0) } catch { $failures += $_ }
}
if ($failures.Count) { throw ($failures -join '; ') }
"""

_PRODUCT = (
    r"""
. $Product
$DesktopCommanderMcpTaskNames = @($Names[0], $Names[1])
$DesktopCommanderMcpPorts = @{}
foreach ($name in $DesktopCommanderMcpTaskNames) {
    $DesktopCommanderMcpPorts[$name] = [int](Get-Content -LiteralPath (Join-Path $PSScriptRoot $name))
}
"""
    + _DEFINITION
)

_PARTIAL_STOP = r"""
function Get-CimInstance {
    [CmdletBinding()]
    param([string]$ClassName, [int]$OperationTimeoutSec)
    CimCmdlets\Get-CimInstance @PSBoundParameters | ForEach-Object {
        if ($_.ProcessId -eq $script:MissingTimeId) {
            [pscustomobject]@{ProcessId=$_.ProcessId; ParentProcessId=$_.ParentProcessId; CreationDate=$null}
        } else { $_ }
    }
}
$issues = [System.Collections.Generic.List[string]]::new()
Invoke-DesktopCommanderMcpStop -Errors $issues
if ($issues.Count -ne 1 -or $issues[0] -notmatch $Names[0] -or $issues[0] -notmatch 'CreationDate') {
    throw "Unexpected stop errors: $issues"
}
"""

_PARTIAL_START = r"""
$DesktopCommanderMcpPorts[$Names[0]] = [int](Get-Content -LiteralPath (Join-Path $PSScriptRoot $Names[2]))
# 続くタスクの起動もこの時間だけ待つため、混んだrunnerでPythonが起動するまでの時間を含める。  pyfltr: allow-comment
$DesktopCommanderMcpWaitSeconds = 10
$issues = [System.Collections.Generic.List[string]]::new()
Invoke-DesktopCommanderMcpStart -Errors $issues
if ($issues.Count -ne 1 -or $issues[0] -notmatch $Names[0]) { throw "Unexpected start errors: $issues" }
"""


def _powershell(root: Path, names: list[str], command: str) -> list[str]:
    script = root / "test.ps1"
    script.write_text(
        "param($Product, $Python, $Worker, $TaskList)\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$env:LOCALAPPDATA = $PSScriptRoot\n"
        "$Names = $TaskList.Split(',')\n" + command,
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            str(Path(__file__).with_name("desktop_commander_mcp.ps1").resolve()),
            str(Path(sys.base_exec_prefix) / "python.exe"),
            str(root / "worker.py"),
            ",".join(names),
        ],
        capture_output=True,
        timeout=35,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return result.stdout.decode("ascii").splitlines()


def _probe(name: str, port: int) -> list[tuple[int, float]]:
    with socket.create_connection(("127.0.0.1", port), timeout=2) as client, client.makefile("r") as response:
        client.shutdown(socket.SHUT_WR)
        label, parent, child = response.read().split()
    assert label == name
    assert psutil.Process(int(child)).ppid() == int(parent)
    return [(int(pid), psutil.Process(int(pid)).create_time()) for pid in (parent, child)]


@contextmanager
def _tasks(tmp_path: Path, *, cold_start: bool = False) -> Generator[tuple[list[str], dict[str, int], Path]]:
    names = [f"dotfiles-test-{uuid.uuid4().hex}" for _ in range(3)]
    targets = names[:2]
    (tmp_path / "worker.py").write_text(_WORKER, encoding="utf-8")
    markers = tmp_path / "dotfiles" / "update-stopped"
    try:
        with ExitStack() as stack:
            if cold_start:
                for name in targets:
                    sock = stack.enter_context(socket.socket())
                    sock.bind(("127.0.0.1", 0))
                    (tmp_path / name).write_text(str(sock.getsockname()[1]), encoding="ascii")
            _powershell(tmp_path, names, ("$ColdStart = $true\n" if cold_start else "") + _SETUP)
        deadline = time.monotonic() + 10
        while None in (published := {name: helpers.read_published(tmp_path / name) for name in names}).values():
            assert time.monotonic() < deadline, list(tmp_path.iterdir())
            time.sleep(0.1)
        ports = {name: int(text) for name, text in published.items() if text is not None}
        yield names, ports, markers
    finally:
        (tmp_path / "done").touch()
        _powershell(tmp_path, names, _DEFINITION + _CLEANUP)


@pytest.mark.parametrize("missing_time", [False, True], ids=["通常", "片方の生成時刻が欠損"])
def test_stop_and_restart_task_trees(tmp_path: Path, *, missing_time: bool) -> None:
    """旧版は時刻欠損時にもタスクを先に止め、共通の目印を残す。  pyfltr: allow-comment"""
    with _tasks(tmp_path) as (names, ports, markers):
        before = {name: _probe(name, ports[name]) for name in names}
        stopped = names[1:2] if missing_time else names[:2]
        stop = "Invoke-DesktopCommanderMcpStop"
        if missing_time:
            stop = f"$MissingTimeId = {before[names[0]][0][0]}\n" + _PARTIAL_STOP
        assert sorted(_powershell(tmp_path, names, _PRODUCT + stop)) == sorted(stopped)
        for name in stopped:
            for pid, created in before[name]:
                assert not psutil.pid_exists(pid) or psutil.Process(pid).create_time() != created
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", ports[name]))
        for name in set(names) - set(stopped):
            assert _probe(name, ports[name]) == before[name]
        assert {path.name for path in markers.iterdir()} == set(stopped)

        assert sorted(_powershell(tmp_path, names, _PRODUCT + "Invoke-DesktopCommanderMcpStart")) == sorted(stopped)
        for name in stopped:
            after = _probe(name, ports[name])
            assert all(process not in before[name] for process in after)
            assert not (markers / name).exists()
        for name in set(names) - set(stopped):
            assert _probe(name, ports[name]) == before[name]


def test_first_start_retries_only_unconfirmed_listener(tmp_path: Path) -> None:
    """旧目印から初回起動し、別タスクの待ち受けを成功とせず、残した目印から再試行する。  pyfltr: allow-comment"""
    with _tasks(tmp_path, cold_start=True) as (names, ports, markers):
        first, second, control = names
        before = _probe(control, ports[control])
        markers.mkdir(parents=True)
        (markers / "desktop-commander-mcp").touch()
        assert _powershell(tmp_path, names, _PRODUCT + _PARTIAL_START) == [second]
        assert {path.name for path in markers.iterdir()} == {first}
        running = {name: _probe(name, ports[name]) for name in names}
        assert running[control] == before
        assert _powershell(tmp_path, names, _PRODUCT + "Invoke-DesktopCommanderMcpStart") == [first]
        assert not (markers / first).exists()
        assert {name: _probe(name, ports[name]) for name in names} == running
