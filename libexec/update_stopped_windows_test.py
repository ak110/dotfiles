"""共通の再開（`libexec/update_stopped.ps1`）と、cmd.exeの終了経路からの再開をWindowsで実行して検証する。

pyfltr: allow-comment
"""

import os
import pathlib
import shutil
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_PS = shutil.which("powershell.exe")

pytestmark = [
    pytest.mark.windows,
    pytest.mark.skipif(os.name != "nt" or _PS is None, reason="cmd.exeとWindows PowerShellの挙動はWindowsで検証する"),
]

_DESKTOP_COMMANDER_STUB = (
    "function Invoke-DesktopCommanderMcpStart {\n"
    "    Add-Content -LiteralPath $env:CALLS -Value 'start'\n"
    "    Remove-Item -LiteralPath (Join-Path $env:LOCALAPPDATA 'dotfiles\\update-stopped\\desktop-commander-mcp')\n"
    "    @('DesktopCommanderBridge')\n}\n"
)


def _libexec(tmp_path: pathlib.Path, *, role: bool = True) -> pathlib.Path:
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    for name in ("update_stopped.ps1", "update_resume_stopped.ps1"):
        shutil.copy2(_ROOT / "libexec" / name, libexec / name)
    with (libexec / "update_resume_stopped.ps1").open("r+", encoding="utf-8-sig") as stream:
        source = stream.read()
        stream.seek(0)
        stream.write("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n" + source)
    with (libexec / "update_stopped.ps1").open("a", encoding="utf-8") as stream:
        stream.write(f"\nfunction Test-DesktopCommanderMcpRole {{ return ${str(role).lower()} }}\n")
    (libexec / "desktop_commander_mcp.ps1").write_text(_DESKTOP_COMMANDER_STUB, encoding="utf-8-sig")
    return libexec


def _environment(tmp_path: pathlib.Path, *names: str) -> dict[str, str]:
    local = tmp_path / "local"
    stopped = local / "dotfiles" / "update-stopped"
    stopped.mkdir(parents=True)
    for name in names:
        (stopped / name).touch()
    environment = dict(os.environ)
    environment.update(
        LOCALAPPDATA=str(local),
        APPDATA=str(tmp_path / "roaming"),
        USERPROFILE=str(tmp_path / "home"),
        CALLS=str(tmp_path / "calls"),
    )
    return environment


def _resume(libexec: pathlib.Path, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert _PS is not None
    return subprocess.run(
        [_PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(libexec / "update_resume_stopped.ps1")],
        env=environment,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )


def _calls(tmp_path: pathlib.Path) -> list[str]:
    calls = tmp_path / "calls"
    return calls.read_text(encoding="utf-8-sig").splitlines() if calls.exists() else []


def test_resume_starts_stopped_and_keeps_unknown_markers(tmp_path: pathlib.Path) -> None:
    """目印のある常駐を起動して目印を消し、知らない名前の目印は新しい版の再開に任せて残す。  pyfltr: allow-comment"""
    environment = _environment(tmp_path, "desktop-commander-mcp", "future-service")
    result = _resume(_libexec(tmp_path), environment)
    assert result.returncode == 0, result.stderr
    assert _calls(tmp_path) == ["start"]
    assert "DesktopCommanderBridgeを再開しました" in result.stderr
    stopped = tmp_path / "local" / "dotfiles" / "update-stopped"
    assert sorted(path.name for path in stopped.iterdir()) == ["future-service"]


def test_media_remote_resume_failure_keeps_marker(tmp_path: pathlib.Path) -> None:
    """pytoolsがなく起動できない回は、失敗を伝えて目印を残し、終了コードは変えない。  pyfltr: allow-comment"""
    environment = _environment(tmp_path, "media-remote")
    result = _resume(_libexec(tmp_path), environment)
    assert result.returncode == 0, result.stderr
    assert "再開できません" in result.stderr
    assert "pytoolsのPythonが見つかりません" in result.stderr
    assert (tmp_path / "local" / "dotfiles" / "update-stopped" / "media-remote").exists()


def _launcher(tmp_path: pathlib.Path, bootstrap: str) -> pathlib.Path:
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    (libexec / "update_bootstrap.ps1").write_text(bootstrap, encoding="utf-8-sig")
    (libexec / "update_resume_stopped.ps1").write_text(
        "Add-Content -LiteralPath $env:CALLS -Value 'resume'\nexit 0\n", encoding="utf-8-sig"
    )
    return _copy_launcher(tmp_path)


def _copy_launcher(tmp_path: pathlib.Path) -> pathlib.Path:
    launcher = tmp_path / "bin" / "update-dotfiles.cmd"
    launcher.parent.mkdir()
    shutil.copy2(_ROOT / "bin" / "update-dotfiles.cmd", launcher)
    return launcher


@pytest.mark.parametrize("stopped", [True, False], ids=["止めた常駐あり", "止めた常駐なし"])
@pytest.mark.parametrize("route", ["bootstrap", "body", "job-bootstrap"])
def test_launcher_resumes_on_exit_paths(tmp_path: pathlib.Path, route: str, stopped: bool) -> None:
    """bootstrapの失敗、本体を起動できない回、jobのbootstrapの失敗のどれでも、終了前に共通の再開を通る。

    pyfltr: allow-comment
    """
    bootstrap = "exit 7\n" if route == "bootstrap" else "if ($PrepareOnly) { exit 1 }\nexit 0\n"
    if route != "bootstrap":
        bootstrap = "param($UvPath, [switch]$PrepareOnly, [switch]$PrintPython, [switch]$ReportOnly)\n" + bootstrap
    launcher = _launcher(tmp_path, bootstrap)
    environment = _environment(tmp_path, *(["desktop-commander-mcp"] if stopped else []))
    environment.pop("CODEX_THREAD_ID", None)
    environment.pop("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", None)
    if route == "job-bootstrap":
        environment["CODEX_THREAD_ID"] = "fixture"
    # uv.exeがないため、本体の経路では本体を起動できずに終わる。  pyfltr: allow-comment
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", str(launcher)],
        env=environment,
        capture_output=True,
        encoding="cp932",
        errors="replace",
        check=False,
        timeout=60,
    )
    expected = {"bootstrap": 7, "job-bootstrap": 1}.get(route)
    if expected is None:
        assert result.returncode != 0, result.stdout + result.stderr
    else:
        assert result.returncode == expected, result.stdout + result.stderr
    assert _calls(tmp_path) == (["resume"] if stopped else [])


def test_resume_partial_failure_is_reported_once(tmp_path: pathlib.Path) -> None:
    environment = _environment(tmp_path, "DesktopCommanderBridge", "McpAuthProxy")
    libexec = _libexec(tmp_path)
    (libexec / "desktop_commander_mcp.ps1").write_text(
        """
function Invoke-DesktopCommanderMcpStart {
    param($Errors)
    Add-Content -LiteralPath $env:CALLS -Value 'start'
    Remove-Item -LiteralPath (Join-Path $env:LOCALAPPDATA 'dotfiles/update-stopped/DesktopCommanderBridge')
    $Errors.Add('McpAuthProxy: timeout')
    'DesktopCommanderBridge'
}
""",
        encoding="utf-8-sig",
    )
    result = _resume(libexec, environment)
    assert result.returncode == 0, result.stderr
    assert _calls(tmp_path) == ["start"]
    assert "DesktopCommanderBridgeを再開しました" in result.stderr
    assert "McpAuthProxy: timeout" in result.stderr
    assert (tmp_path / "local" / "dotfiles" / "update-stopped" / "McpAuthProxy").exists()


_STAGE = r"""
$script:stageInterrupted = $false
function Write-UpdateError { param($Message) [Console]::Error.WriteLine($Message) }
function Get-CimInstance {}
function Invoke-UpdateStage {
    param($Name,$Classification,$Seconds,$Program,$Arguments,[switch]$Probe,[scriptblock]$Run)
    if ($Arguments[0] -eq 'self') {
        if ($env:OUTCOME -in 'Y','N') {
            try {
                [IO.File]::WriteAllText("$env:CALLS.tmp", "$PID")
                [IO.File]::Move("$env:CALLS.tmp", "$env:CALLS.pid")
                Start-Sleep -Seconds 30
            } finally { $script:stageInterrupted = $true }
            throw [TimeoutException]::new('Ctrl+C timeout')
        }
    } elseif ($Arguments[1] -eq 'dir') {
        $script:lastStageOutput = $env:LOCALAPPDATA
    } elseif ($Arguments[1] -eq 'list') {
        $script:lastStageOutput = '[{"key":"cpython-3.15.0-fixture","path":null}]'
    } elseif ($Arguments[1] -eq 'find') {
        if ($env:OUTCOME -eq 'job-dispatch') { throw 'fixture' }
        $script:lastStageOutput = $env:FIXTURE_PYTHON
    }
    return 0
}
"""

_TASK = r"""
function Invoke-DesktopCommanderMcpStop {
    param($Errors)
    Set-UpdateStoppedMarker 'DesktopCommanderBridge'
    Add-Content -LiteralPath $env:CALLS -Value 'stop'
    'DesktopCommanderBridge'
}
function Invoke-DesktopCommanderMcpStart {
    param($Errors)
    Remove-Item -LiteralPath (Join-Path (Get-UpdateStoppedDirectory) 'DesktopCommanderBridge')
    Add-Content -LiteralPath $env:CALLS -Value 'start'
    'DesktopCommanderBridge'
}
"""


@pytest.fixture(scope="module")
def body_exe(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    assert _PS is not None
    root = tmp_path_factory.mktemp("update-body")
    script = root / "build.ps1"
    script.write_text(
        """
$ErrorActionPreference = 'Stop'
Add-Type -OutputAssembly (Join-Path $PSScriptRoot 'body.exe') -OutputType ConsoleApplication -TypeDefinition @'
using System;
using System.IO;
public class Body {
    public static int Main() {
        if (Environment.GetCommandLineArgs()[0].EndsWith("dotfiles-post-apply.exe")) return 0;
        File.AppendAllText(Environment.GetEnvironmentVariable("CALLS"), "body\\n");
        return Environment.GetEnvironmentVariable("OUTCOME") == "failure" ? 17 : 0;
    }
}
'@
""",
        encoding="utf-8-sig",
    )
    subprocess.run([_PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], check=True, timeout=30)
    return root / "body.exe"


# CTRL_C_EVENTは同じconsole全体へ届く。新規consoleで起動した専用の送信役だけが、  pyfltr: allow-comment
# 参加者を照合してから送る。cmdの表示を待って、実際の入力バッファに回答する。  pyfltr: allow-comment
_CONSOLE_DRIVER = r"""
import ctypes as c
import msvcrt
import os
import pathlib
import signal
import struct
import subprocess
import sys
import time

kernel = c.windll.kernel32
def check_console(*expected):
    pids = (c.c_ulong * 4)()
    count = kernel.GetConsoleProcessList(pids, len(pids))
    if count != len(expected) or set(pids[:count]) != set(expected):
        raise RuntimeError(("unexpected console", count, list(pids)))

check_console(os.getpid())
source = os.open("CONIN$", os.O_RDWR)
screen = os.open("CONOUT$", os.O_RDWR)
hin = c.c_void_p(msvcrt.get_osfhandle(source))
hout = c.c_void_p(msvcrt.get_osfhandle(screen))
pid_file = pathlib.Path(os.environ["CALLS"] + ".pid")
answer = os.environ["OUTCOME"]
with subprocess.Popen(["cmd.exe", "/d", "/c", sys.argv[1]], stdin=source, stdout=screen, stderr=screen) as cmd:
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                published = pid_file.read_text()
                break
            except (FileNotFoundError, PermissionError):
                pass
            if time.monotonic() >= deadline or cmd.poll() is not None:
                raise RuntimeError(("bootstrap", cmd.poll()))
            time.sleep(0.05)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        check_console(os.getpid(), cmd.pid, int(published))
        if not kernel.GenerateConsoleCtrlEvent(0, 0):
            raise c.WinError()
        buffer = c.create_unicode_buffer(4096)
        size = c.c_ulong()
        deadline = time.monotonic() + 20
        while True:
            if not kernel.ReadConsoleOutputCharacterW(hout, buffer, len(buffer), 0, c.byref(size)):
                raise c.WinError()
            if "Y/N" in buffer[:size.value].upper():
                break
            if cmd.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(("prompt", cmd.poll(), buffer[:size.value].rstrip()))
            time.sleep(0.05)
        check_console(os.getpid(), cmd.pid)
        # INPUT_RECORD: KEY_EVENT、押下/解放、反復、仮想キー、スキャン、Unicode、修飾キー。
        events = b"".join(struct.pack("<H2xIHHHHI", 1, down, 1, ord(ch), 0, ord(ch), 0)
                          for ch in answer + "\r" for down in (1, 0))
        if not kernel.WriteConsoleInputW(hin, events, 4, c.byref(size)) or size.value != 4:
            raise c.WinError()
        cmd.wait(timeout=20)
    finally:
        if cmd.poll() is None:
            cmd.kill()
"""


@pytest.mark.parametrize("outcome", ["success", "failure", "Y", "N", "retrieval", "job-dispatch", "no-role"])
def test_cmd_update_lifecycle(tmp_path: pathlib.Path, body_exe: pathlib.Path, outcome: str) -> None:
    libexec = _libexec(tmp_path, role=outcome != "no-role")
    shutil.copy2(_ROOT / "libexec" / "update_bootstrap.ps1", libexec)
    (libexec / "locking_process.ps1").write_text(
        "function Get-PytoolsEnvLockingProcess {}\nfunction Invoke-PytoolsMediaRemoteStop {}\n", encoding="utf-8-sig"
    )
    (libexec / "update_stage.ps1").write_text(_STAGE, encoding="utf-8-sig")
    (libexec / "desktop_commander_mcp.ps1").write_text(_TASK, encoding="utf-8-sig")
    (libexec / "update_dotfiles_job.py").write_text(
        "import os, sys\nassert sys.argv[1] == 'job'\nwith open(os.environ['CALLS'], 'a') as f: f.write('job\\n')\n",
        encoding="utf-8",
    )
    launcher = _copy_launcher(tmp_path)
    environment = _environment(tmp_path)
    for key in ("CODEX_THREAD_ID", "AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "UPDATE_DOTFILES_BOOTSTRAP_REPORT"):
        environment.pop(key, None)
    environment.update(OUTCOME=outcome, FIXTURE_PYTHON=sys.executable)
    if outcome == "job-dispatch":
        environment.update(CODEX_THREAD_ID="fixture", AGENT_TOOLKIT_PROCESS_LOOP_SESSION="1")
    uv = tmp_path / "home" / ".local" / "bin" / "uv.exe"
    uv.parent.mkdir(parents=True)
    shutil.copy2(body_exe, uv)
    shutil.copy2(body_exe, uv.with_name("dotfiles-post-apply.exe"))
    stopped = tmp_path / "local" / "dotfiles" / "update-stopped"
    marker = stopped / "DesktopCommanderBridge"
    if outcome == "no-role":
        marker.touch()
    if outcome in ("Y", "N"):
        assert sys.platform == "win32"
        result = subprocess.run(
            [str(pathlib.Path(sys.base_exec_prefix) / "python.exe"), "-I", "-c", _CONSOLE_DRIVER, str(launcher)],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            capture_output=True,
            env=environment,
            timeout=75,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert _calls(tmp_path) == []
    else:
        args = ["job", "00000000-0000-0000-0000-000000000000"] if outcome == "retrieval" else []
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", str(launcher), *args], env=environment, capture_output=True, check=False, timeout=60
        )
        assert result.returncode == {"failure": 17, "job-dispatch": 1}.get(outcome, 0), result.stderr
        expected = {"retrieval": ["job"], "job-dispatch": []}.get(outcome, ["body"])
        assert _calls(tmp_path) == expected, result.stderr
    assert marker.exists() == (outcome == "no-role")
