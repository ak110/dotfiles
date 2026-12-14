"""更新の間に止めた常駐を、更新本体とjobのworkerがどの終わり方でも再開に回すことを検証する。  pyfltr: allow-comment

再開そのもの（`libexec/update_stopped.ps1`）とcmd.exeの経路はWindowsの試験が実行して確かめる。
"""

# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

# pylint: disable=protected-access

import json
import pathlib
import shutil
import subprocess
from typing import Any

import filelock
import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402  # pylint: disable=wrong-import-position
    import update_dotfiles_job  # noqa: E402  # pylint: disable=wrong-import-position
    import update_dotfiles_runtime  # noqa: E402  # pylint: disable=wrong-import-position
    import update_stopped_services  # noqa: E402  # pylint: disable=wrong-import-position
    from update_dotfiles_test_helpers import _fake_popen, _fake_run  # noqa: E402  # pylint: disable=wrong-import-position
    from update_dotfiles_test_helpers import _isolate_update_reports as _isolate_update_reports  # noqa: E402  # pylint: disable=wrong-import-position
    from update_dotfiles_test_helpers import _no_codex_processes as _no_codex_processes  # noqa: E402  # pylint: disable=wrong-import-position
    from update_dotfiles_test_helpers import _own_git_process_scan as _own_git_process_scan  # noqa: E402  # pylint: disable=wrong-import-position
    from update_dotfiles_test_helpers import _separate_git_recovery as _separate_git_recovery  # noqa: E402  # pylint: disable=wrong-import-position
    from update_dotfiles_test_helpers import _skip_agent_toolkit_prepare as _skip_agent_toolkit_prepare  # noqa: E402  # pylint: disable=wrong-import-position

    from pytools._internal import setup_desktop_commander_mcp, setup_media_remote  # noqa: E402  # pylint: disable=wrong-import-position

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_RESUME_SCRIPT = "update_resume_stopped.ps1"


@pytest.fixture(name="stopped_marker")
def _stopped_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setattr(update_stopped_services, "_WINDOWS", True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    marker = tmp_path / "local" / "dotfiles" / "update-stopped" / "desktop-commander-mcp"
    marker.parent.mkdir(parents=True)
    marker.touch()
    return marker


def _resume_calls(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if call[0] == "powershell" and call[-1].endswith(_RESUME_SCRIPT)]


@pytest.mark.parametrize(
    ("failed", "expected"),
    [({"git": 1}, 1), ({"init": 1}, 1), ({"apply": 1}, 1)],
    ids=["Git更新の失敗", "chezmoi initの失敗", "chezmoi applyの失敗"],
)
@pytest.mark.usefixtures("stopped_marker")
def test_abort_stage_failure_resumes_before_exit(
    monkeypatch: pytest.MonkeyPatch, failed: dict[str, int], expected: int
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen(failed, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run(failed, calls))
    assert update_dotfiles.main([]) == expected
    assert len(_resume_calls(calls)) == 1


@pytest.mark.usefixtures("stopped_marker")
def test_ctrl_c_during_update_resumes_before_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    fake = _fake_run({}, calls)

    def run(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if argv[:2] == ["chezmoi", "apply"]:
            raise KeyboardInterrupt
        return fake(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", run)
    assert update_dotfiles.main([]) == 130
    assert len(_resume_calls(calls)) == 1


@pytest.mark.usefixtures("stopped_marker")
def test_lock_failure_resumes_before_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))

    def busy() -> Any:
        raise filelock.Timeout("update.lock")

    monkeypatch.setattr(update_dotfiles, "_acquire_update_lock", busy)
    assert update_dotfiles.main([]) == 1
    assert len(_resume_calls(calls)) == 1


@pytest.mark.parametrize("post_apply_resumed", [True, False], ids=["post-applyが再開済み", "目印が残る"])
def test_success_resumes_only_what_remains(
    monkeypatch: pytest.MonkeyPatch, stopped_marker: pathlib.Path, post_apply_resumed: bool
) -> None:
    calls: list[list[str]] = []
    fake = _fake_run({}, calls)

    def run(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if argv[:2] == ["chezmoi", "apply"] and post_apply_resumed:
            stopped_marker.unlink()
        return fake(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", run)
    assert update_dotfiles.main([]) == 0
    assert len(_resume_calls(calls)) == (0 if post_apply_resumed else 1)


def test_resume_is_skipped_outside_windows(monkeypatch: pytest.MonkeyPatch, stopped_marker: pathlib.Path) -> None:
    monkeypatch.setattr(update_stopped_services, "_WINDOWS", False)
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("Windows以外では再開を起動しない"))
    update_stopped_services.resume()
    assert stopped_marker.exists()


@pytest.mark.usefixtures("stopped_marker")
@pytest.mark.parametrize("failure", ["exit", "missing"])
def test_resume_failure_is_reported_without_raising(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    def run(argv: list[str], *_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if failure == "missing":
            raise FileNotFoundError("powershell")
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(subprocess, "run", run)
    update_stopped_services.resume()
    assert "update-dotfilesを再実行してください" in capsys.readouterr().err


@pytest.fixture(name="job")
def _job(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    job = tmp_path / "job"
    job.mkdir()
    (job / "input.json").write_text(json.dumps({"arguments": []}), encoding="utf-8")
    monkeypatch.setattr(update_dotfiles_job.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(update_dotfiles_job.ctypes, "CDLL", lambda *_args, **_kwargs: type("L", (), {"prctl": lambda *_a: 0})())
    return job


@pytest.mark.parametrize("outcome", ["success", "failure", "error", "interrupted"])
def test_job_worker_resumes_on_every_exit(monkeypatch: pytest.MonkeyPatch, job: pathlib.Path, outcome: str) -> None:
    """jobの呼び出し元はworkerより先に終わりうるため、workerが止めた常駐を再開する。  pyfltr: allow-comment"""
    events: list[str] = []

    def run_command(command: list[str], *_args: Any) -> int:
        events.append("update" if "update_script_run.py" in command[1] else "prune")
        if outcome == "error":
            raise OSError("broken")
        if outcome == "interrupted":
            raise KeyboardInterrupt
        return 0 if outcome == "success" else 1

    monkeypatch.setattr(update_dotfiles_job, "_run_command", run_command)
    monkeypatch.setattr(update_dotfiles_job, "resume_stopped_services", lambda: events.append("resume"))
    if outcome == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            update_dotfiles_job._worker(job)
    else:
        update_dotfiles_job._worker(job)
    assert events[-1] == "resume"
    assert events.count("resume") == 1
    assert (job / "result.json").exists()


def test_job_launch_failure_resumes(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """workerを起動できなかった回は、bootstrapが止めた常駐を呼び出し元が再開する。  pyfltr: allow-comment"""
    events: list[str] = []
    monkeypatch.setattr(update_dotfiles_job, "state_root", lambda: tmp_path / "jobs")

    def popen(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("cannot start")

    monkeypatch.setattr(update_dotfiles_job.subprocess, "Popen", popen)
    monkeypatch.setattr(update_dotfiles_job, "resume_stopped_services", lambda: events.append("resume"))
    assert update_dotfiles_job.main([]) == 1
    assert events == ["resume"]


def test_marker_location_is_shared() -> None:
    """止める側と再開する側が同じ目印の場所と名前を使う。  pyfltr: allow-comment"""
    shared = update_stopped_services.STOPPED_DIRECTORY.parts
    assert shared == ("dotfiles", "update-stopped")
    common = (_ROOT / "libexec" / "update_stopped.ps1").read_text(encoding="utf-8-sig")
    assert "Join-Path $env:LOCALAPPDATA 'dotfiles\\update-stopped'" in common
    assert "'desktop-commander-mcp'" in common
    assert f"'{setup_media_remote.STOPPED_MARKER_NAME}' {{" in common
    helper = (_ROOT / "libexec" / "desktop_commander_mcp.ps1").read_text(encoding="utf-8-sig")
    for name in setup_desktop_commander_mcp.TASK_NAMES:
        assert f"'{name}'" in common
        assert f"'{name}'" in helper
        assert setup_desktop_commander_mcp.marker_path(name).parts[-3:] == (*shared, name)
    assert setup_media_remote.stopped_marker().parts[-3:] == (*shared, setup_media_remote.STOPPED_MARKER_NAME)


@pytest.mark.usefixtures("stopped_marker")
def test_resume_bounds_only_with_tree_reclaiming_runner(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """時間上限は子孫を回収できる実行関数を渡した時だけ付け、その失敗も終了を妨げない。  pyfltr: allow-comment"""
    received: list[dict[str, Any]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        received.append(kwargs)
        raise subprocess.TimeoutExpired(argv, 300)

    def plain(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        received.append(kwargs)
        return subprocess.CompletedProcess(argv, 0)

    update_stopped_services.resume(runner)
    monkeypatch.setattr(subprocess, "run", plain)
    update_stopped_services.resume()
    assert received[0]["timeout"] > 0
    assert "timeout" not in received[1]
    assert "timed out after 300 seconds" in capsys.readouterr().err


@pytest.mark.parametrize("ready", [True, False])
def test_migration_requires_both_owned_listeners(tmp_path: pathlib.Path, ready: bool) -> None:
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShellが必要")
    legacy = tmp_path / "services" / "mcp-auth-proxy"
    legacy.mkdir(parents=True)
    for name in ("run_proxy.pyw", "run_bridge.pyw", "server.py"):
        (legacy / name).touch()
    script = tmp_path / "test.ps1"
    script.write_text(
        """
param($Helper, $Ready)
$env:USERPROFILE = $PSScriptRoot
. $Helper
function Test-DesktopCommanderMcpReady { return $Ready -eq '1' }
Invoke-UpdateMcpMigrationCleanup
""",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-File", str(script), str(_ROOT / "libexec/update_stopped.ps1"), str(int(ready))],
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert legacy.exists() is not ready
