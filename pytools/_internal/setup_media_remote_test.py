import base64
import datetime
import json
import logging
import os
import pathlib
import shutil
import subprocess
import sys
import time
import typing

import psutil
import pytest

from pytools._internal import setup_media_remote
from pytools._internal._test_helpers import make_branching_fake as _make_branching_fake
from pytools._internal._test_helpers import make_static_fake as _make_static_fake
from pytools._internal._test_helpers import ok_result as _ok

pytestmark = pytest.mark.usefixtures("own_process_tree")


def _expected_vbs(exe: pathlib.Path) -> str:
    return f'CreateObject("WScript.Shell").Run """{exe}"" serve", 0, False\n'


_REAL_RESTART = setup_media_remote._restart  # pylint: disable=protected-access


@pytest.fixture(name="windows_stheno")
def _windows_stheno(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:

    monkeypatch.setattr(setup_media_remote, "_restart", lambda _vbs, _exe: None)
    monkeypatch.setattr(setup_media_remote.pathlib.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    monkeypatch.setattr(setup_media_remote.host_roles.socket, "gethostname", lambda: "Stheno")
    exe = tmp_path / ".local" / "bin" / "dotfiles-media-remote.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.touch()
    return tmp_path


def _mark_stopped() -> pathlib.Path:
    marker = setup_media_remote.stopped_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    return marker


@pytest.fixture(name="startup_dir")
def _startup_dir(windows_stheno: pathlib.Path) -> pathlib.Path:
    startup = windows_stheno / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup.mkdir(parents=True)
    return startup


@pytest.fixture(name="vbs_path")
def _vbs_path(windows_stheno: pathlib.Path) -> pathlib.Path:
    return windows_stheno / "AppData" / "Local" / "dotfiles" / "media-remote" / "launch.vbs"


@pytest.fixture(name="exe_path")
def _exe_path(windows_stheno: pathlib.Path) -> pathlib.Path:
    return windows_stheno / ".local" / "bin" / "dotfiles-media-remote.exe"


@pytest.mark.usefixtures("windows_stheno")
def test_startup_dir_missing_returns_false(monkeypatch: pytest.MonkeyPatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(
        setup_media_remote.common,
        "run_subprocess",
        _make_static_fake(calls),
    )
    assert setup_media_remote.run().changed is False
    assert not calls


@pytest.mark.usefixtures("startup_dir")
def test_exe_missing_skips(exe_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):

    exe_path.unlink()
    calls: list[list[str]] = []
    monkeypatch.setattr(
        setup_media_remote.common,
        "run_subprocess",
        _make_static_fake(calls),
    )
    assert setup_media_remote.run().changed is False
    assert not calls


@pytest.mark.usefixtures("startup_dir")
def test_creates_shortcut_and_vbs_when_missing(
    exe_path: pathlib.Path,
    vbs_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[list[str]] = []
    monkeypatch.setattr(
        setup_media_remote.common,
        "run_subprocess",
        _make_static_fake(calls, _ok()),
    )

    assert setup_media_remote.run().changed is True

    assert vbs_path.is_file()
    assert vbs_path.read_text(encoding="utf-8") == _expected_vbs(exe_path)

    # `.lnk`生成PowerShellスクリプト内にwscript.exeターゲットとVBSパスが渡されている。
    cmd_strings = [" ".join(c) for c in calls]
    save_scripts = [s for s in cmd_strings if "Save()" in s]
    assert save_scripts
    assert any(setup_media_remote.LNK_NAME in s for s in save_scripts)
    assert any(setup_media_remote.WSCRIPT_PATH in s for s in save_scripts)
    assert any(str(vbs_path) in s for s in save_scripts)


@pytest.mark.usefixtures("startup_dir")
def test_create_shortcut_failure_returns_false(
    exe_path: pathlib.Path,
    vbs_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """VBS配置済みの状態で`.lnk`生成PowerShellが失敗したとき`run()`は`False`を返す。"""
    vbs_path.parent.mkdir(parents=True, exist_ok=True)
    vbs_path.write_text(_expected_vbs(exe_path), encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        setup_media_remote.common,
        "run_subprocess",
        _make_static_fake(calls, _ok(returncode=1)),
    )
    assert setup_media_remote.run().changed is False
    cmd_strings = [" ".join(c) for c in calls]
    assert any("Save()" in s for s in cmd_strings)


def test_idempotent_when_vbs_and_lnk_match(
    startup_dir: pathlib.Path,
    exe_path: pathlib.Path,
    vbs_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    lnk = startup_dir / setup_media_remote.LNK_NAME
    lnk.touch()
    vbs_path.parent.mkdir(parents=True, exist_ok=True)
    vbs_path.write_text(_expected_vbs(exe_path), encoding="utf-8")
    expected_args = f'"{vbs_path}"'
    calls: list[list[str]] = []
    monkeypatch.setattr(
        setup_media_remote.common,
        "run_subprocess",
        _make_branching_fake(
            calls,
            _ok(),
            _ok(stdout=f"{setup_media_remote.WSCRIPT_PATH}\t{expected_args}"),
        ),
    )
    assert setup_media_remote.run().changed is False
    cmd_strings = [" ".join(c) for c in calls]
    assert not any("Save()" in s for s in cmd_strings)


def test_existing_pythonw_lnk_is_overwritten(
    startup_dir: pathlib.Path,
    exe_path: pathlib.Path,
    vbs_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """TargetPathが`pythonw.exe`の`.lnk`を新しいショートカット設定で上書きする。"""
    del exe_path
    lnk = startup_dir / setup_media_remote.LNK_NAME
    lnk.touch()
    calls: list[list[str]] = []
    old_target = str(pathlib.Path.home() / ".local" / "share" / "uv" / "tools" / "pytools" / "Scripts" / "pythonw.exe")
    monkeypatch.setattr(
        setup_media_remote.common,
        "run_subprocess",
        _make_branching_fake(
            calls,
            _ok(),
            _ok(stdout=f"{old_target}\t-m pytools.media_remote serve"),
        ),
    )
    assert setup_media_remote.run().changed is True
    assert vbs_path.is_file()
    cmd_strings = [" ".join(c) for c in calls]
    save_scripts = [s for s in cmd_strings if "Save()" in s]
    assert save_scripts
    assert any(setup_media_remote.WSCRIPT_PATH in s for s in save_scripts)


def test_non_stheno_removes_existing_lnk_and_vbs(
    startup_dir: pathlib.Path,
    vbs_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(setup_media_remote.host_roles.socket, "gethostname", lambda: "other-host")
    lnk = startup_dir / setup_media_remote.LNK_NAME
    lnk.touch()
    vbs_path.parent.mkdir(parents=True, exist_ok=True)
    vbs_path.write_text("dummy", encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        setup_media_remote.common,
        "run_subprocess",
        _make_static_fake(calls),
    )
    assert setup_media_remote.run().changed is True
    assert not lnk.is_file()
    assert not vbs_path.is_file()
    assert not calls


@pytest.mark.usefixtures("startup_dir")
def test_non_stheno_without_existing_assets_is_noop(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(setup_media_remote.host_roles.socket, "gethostname", lambda: "other-host")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        setup_media_remote.common,
        "run_subprocess",
        _make_static_fake(calls),
    )
    assert setup_media_remote.run().changed is False
    assert not calls


class _FakeProcess:
    def __init__(self, pid: int, exe: str | None, cmdline: list[str], killed: list[int]) -> None:
        self.pid = pid
        self._info: dict[str, object] = {"exe": exe, "cmdline": cmdline}
        self._killed = killed

    def as_dict(self, attrs: list[str]) -> dict[str, object]:
        return {name: self._info[name] for name in attrs}

    def kill(self) -> None:
        self._killed.append(self.pid)


def _patch_processes(monkeypatch: pytest.MonkeyPatch, processes: list[_FakeProcess]) -> None:
    by_pid = {process.pid: process for process in processes}

    def listed(*_args: object, **_kwargs: object) -> list[_FakeProcess]:
        return processes

    def current(pid: int, **_kwargs: object) -> _FakeProcess:
        return by_pid[pid]

    monkeypatch.setattr(setup_media_remote.psutil, "process_iter", listed)
    monkeypatch.setattr(setup_media_remote.psutil, "Process", current)


@pytest.mark.parametrize(
    ("stopped", "reinstall", "expected_kill", "expected_start"),
    [
        ("1", "1", False, False),
        ("1", "", False, False),
        ("", "1", False, False),
        ("", "", True, True),
    ],
)
@pytest.mark.usefixtures("startup_dir")
def test_restart_after_reinstall_and_symptomatic_restart(
    monkeypatch: pytest.MonkeyPatch,
    exe_path: pathlib.Path,
    vbs_path: pathlib.Path,
    stopped: str,
    reinstall: str,
    expected_kill: bool,
    expected_start: bool,
) -> None:
    monkeypatch.setattr(setup_media_remote, "_restart", _REAL_RESTART)
    if stopped:
        _mark_stopped()
    monkeypatch.setenv(setup_media_remote.REINSTALL_ENV, reinstall)
    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", _make_static_fake([]))
    monkeypatch.setattr(setup_media_remote, "_is_up_to_date", lambda _lnk, _vbs: True)
    killed: list[int] = []
    processes = [
        _FakeProcess(1, str(exe_path).upper(), [str(exe_path), "serve"], killed),
        _FakeProcess(2, r"C:\Python\python.exe", ["python", "-m", "pytools.media_remote", "serve"], killed),
        _FakeProcess(3, r"C:\other.exe", ["other"], killed),
    ]
    _patch_processes(monkeypatch, processes)
    monkeypatch.setattr(setup_media_remote.psutil, "wait_procs", lambda procs, timeout: (procs, []))
    launched: list[list[str]] = []

    def fake_start(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        launched.append(command)
        return _ok()

    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", fake_start)

    outcome = setup_media_remote.run()

    assert outcome.failure is None
    # 更新の間に止めたものはpost-applyでは起動せず、目印を残して共通の再開に任せる。  pyfltr: allow-comment
    assert setup_media_remote.stopped_marker().exists() == bool(stopped)
    assert killed == ([1, 2] if expected_kill else [])
    scripts = [base64.b64decode(command[-1]).decode("utf-16le") for command in launched]
    assert len(scripts) == (2 if expected_start else 0)
    if expected_start:
        listing, script = scripts
        assert "Get-ScheduledTask -TaskPath '\\' -TaskName 'dotfiles-media-remote-*'" in listing
        assert "Register-ScheduledTask" not in listing
        assert "Unregister-ScheduledTask" not in listing
        assert str(vbs_path) in script
        assert "-LogonType Interactive" in script
        assert "SessionId -in $sessions" in script
        assert "dotfiles-media-remote-*" not in script
        assert "Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue" in script


_NOW = datetime.datetime(2026, 12, 9, 12, 0, 0, tzinfo=datetime.UTC)
_HEX = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    ("name", "state", "last_run", "expected"),
    [
        (f"dotfiles-media-remote-20261209T114959Z-{_HEX}", "Ready", None, True),
        (f"dotfiles-media-remote-20261209T114959Z-{_HEX}", "Disabled", None, True),
        (f"dotfiles-media-remote-20261209T115000Z-{_HEX}", "Ready", None, False),
        (f"dotfiles-media-remote-20261209T115959Z-{_HEX}", "Ready", None, False),
        (f"dotfiles-media-remote-20261209T115959Z-{_HEX}", "Ready", _NOW - datetime.timedelta(hours=1), False),
        (f"dotfiles-media-remote-20261201T000000Z-{_HEX}", "Queued", None, False),
        (f"dotfiles-media-remote-20261201T000000Z-{_HEX}", "Running", None, False),
        (f"dotfiles-media-remote-20261201T000000Z-{_HEX}", "Unknown", None, False),
        (f"dotfiles-media-remote-{_HEX}", "Ready", None, True),
        (f"dotfiles-media-remote-{_HEX}", "Ready", _NOW - datetime.timedelta(minutes=11), True),
        (f"dotfiles-media-remote-{_HEX}", "Ready", _NOW - datetime.timedelta(minutes=1), False),
        (f"dotfiles-media-remote-{_HEX}", "Running", None, False),
        ("dotfiles-media-remote-manual", "Ready", None, False),
        (f"dotfiles-media-remote-20261201T000000Z-{_HEX}-copy", "Ready", None, False),
    ],
)
def test_is_stale_task(name: str, state: str, last_run: datetime.datetime | None, expected: bool) -> None:
    assert setup_media_remote._is_stale_task(name, state, last_run, _NOW) is expected  # pylint: disable=protected-access


def test_temp_task_name_is_judged_by_its_start_time() -> None:
    name = setup_media_remote._temp_task_name(_NOW)  # pylint: disable=protected-access
    is_stale = setup_media_remote._is_stale_task  # pylint: disable=protected-access
    assert not is_stale(name, "Ready", None, _NOW + datetime.timedelta(minutes=10))
    assert is_stale(name, "Ready", None, _NOW + datetime.timedelta(minutes=10, seconds=1))


def _fake_task_scheduler(
    listed: list[dict[str, object]], unregister_stdout: str
) -> tuple[list[str], typing.Callable[..., subprocess.CompletedProcess[str]]]:
    scripts: list[str] = []

    def fake(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        script = base64.b64decode(command[-1]).decode("utf-16le")
        scripts.append(script)
        if "Get-ScheduledTask" in script:
            return _ok(stdout=json.dumps(listed))
        return _ok(stdout=unregister_stdout)

    return scripts, fake


def test_cleanup_removes_only_stale_tasks_and_warns_failures(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stale_new = f"dotfiles-media-remote-20261209T100000Z-{_HEX}"
    stale_legacy = f"dotfiles-media-remote-{_HEX}"
    fresh = f"dotfiles-media-remote-20261209T115959Z-{_HEX}"
    running = f"dotfiles-media-remote-20261209T100000Z-{'f' * 32}"
    listed: list[dict[str, object]] = [
        {"Name": stale_new, "State": "Ready", "LastRun": None},
        {"Name": stale_legacy, "State": "Ready", "LastRun": int((_NOW - datetime.timedelta(days=1)).timestamp())},
        {"Name": fresh, "State": "Ready", "LastRun": None},
        {"Name": running, "State": "Running", "LastRun": None},
    ]
    scripts, fake = _fake_task_scheduler(listed, f"{stale_legacy}\r\n")
    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", fake)

    with caplog.at_level(logging.INFO, logger=setup_media_remote.logger.name):
        setup_media_remote._cleanup_stale_tasks(_NOW)  # pylint: disable=protected-access

    assert len(scripts) == 2
    unregister = scripts[1]
    assert f"'{stale_new}'" in unregister and f"'{stale_legacy}'" in unregister
    assert fresh not in unregister and running not in unregister
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "1件削除できない" in warnings[0] and stale_legacy in warnings[0]
    assert any("1件削除" in record.getMessage() for record in caplog.records if record.levelno == logging.INFO)


@pytest.mark.parametrize("listing_stdout", ["{broken", None])
def test_cleanup_failure_warns_without_unregistering(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, listing_stdout: str | None
) -> None:
    calls: list[list[str]] = []

    def fake(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str] | None:
        calls.append(command)
        return None if listing_stdout is None else _ok(stdout=listing_stdout)

    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", fake)

    with caplog.at_level(logging.WARNING, logger=setup_media_remote.logger.name):
        setup_media_remote._cleanup_stale_tasks(_NOW)  # pylint: disable=protected-access

    assert len(calls) == 1
    assert [record for record in caplog.records if record.levelno == logging.WARNING]


def test_cleanup_reports_all_stale_tasks_when_unregister_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stale = f"dotfiles-media-remote-20261209T100000Z-{_HEX}"
    listed: list[dict[str, object]] = [{"Name": stale, "State": "Ready", "LastRun": None}]

    def fake(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str] | None:
        script = base64.b64decode(command[-1]).decode("utf-16le")
        return _ok(stdout=json.dumps(listed)) if "Get-ScheduledTask" in script else None

    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", fake)

    with caplog.at_level(logging.WARNING, logger=setup_media_remote.logger.name):
        setup_media_remote._cleanup_stale_tasks(_NOW)  # pylint: disable=protected-access

    assert any(stale in record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)


@pytest.mark.usefixtures("startup_dir")
def test_restart_waits_for_slow_interactive_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_media_remote, "_restart", _REAL_RESTART)
    monkeypatch.setenv(setup_media_remote.REINSTALL_ENV, "")
    monkeypatch.setattr(setup_media_remote.psutil, "process_iter", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(setup_media_remote, "_is_up_to_date", lambda _lnk, _vbs: True)

    def delayed_start(command: list[str], *, timeout: float, tag: str) -> subprocess.CompletedProcess[str] | None:
        assert command[0] == "powershell" and tag == "media-remote"
        return _ok() if timeout > 45.0 else None

    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", delayed_start)

    assert setup_media_remote.run().failure is None


@pytest.mark.usefixtures("startup_dir")
def test_restart_does_nothing_on_other_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_media_remote, "_restart", _REAL_RESTART)
    monkeypatch.setattr(setup_media_remote.host_roles.socket, "gethostname", lambda: "euryale")
    marker = _mark_stopped()
    monkeypatch.setattr(setup_media_remote.psutil, "process_iter", lambda *_args, **_kwargs: pytest.fail("停止しない"))
    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", lambda *_args, **_kwargs: pytest.fail("起動しない"))

    assert setup_media_remote.run().failure is None
    assert marker.exists()


@pytest.mark.parametrize("unavailable", [True, False])
@pytest.mark.usefixtures("startup_dir")
def test_interactive_restart_failure_is_not_reported_as_restored(monkeypatch: pytest.MonkeyPatch, unavailable: bool) -> None:
    """対話セッション不在や一時タスクの失敗を復帰済みとして扱わず、診断と、共通の再開に渡す目印を保持する。

    pyfltr: allow-comment
    """
    monkeypatch.setattr(setup_media_remote, "_restart", _REAL_RESTART)
    monkeypatch.setenv(setup_media_remote.REINSTALL_ENV, "")
    monkeypatch.setattr(setup_media_remote.psutil, "process_iter", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(setup_media_remote, "_is_up_to_date", lambda _lnk, _vbs: True)
    failure = None if unavailable else subprocess.CompletedProcess([], 23, "task failed", "interactive session unavailable")

    def failed_start(_command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str] | None:
        return failure

    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", failed_start)

    outcome = setup_media_remote.run()

    assert outcome.failure is not None
    assert setup_media_remote.stopped_marker().exists()
    assert outcome.next_action and "update-dotfiles" in outcome.next_action
    if unavailable:
        assert "実行に失敗" in outcome.failure
    else:
        assert "interactive session unavailable" in outcome.failure
        assert "task failed" in outcome.failure


@pytest.mark.real_host
@pytest.mark.skipif(
    os.name == "nt", reason="仮想環境のpython.exeは本体を子として起動するため、起動したPIDだけに走査を限定できない"
)
@pytest.mark.parametrize("current_target", [True, False], ids=["current-target", "previous-generation-target"])
@pytest.mark.usefixtures("startup_dir")
def test_symptomatic_restart_selects_and_stops_current_generation(
    monkeypatch: pytest.MonkeyPatch, exe_path: pathlib.Path, current_target: bool
) -> None:
    monkeypatch.setattr(setup_media_remote, "_restart", _REAL_RESTART)
    monkeypatch.setenv(setup_media_remote.REINSTALL_ENV, "")
    monkeypatch.setattr(setup_media_remote.common, "run_subprocess", _make_static_fake([]))
    monkeypatch.setattr(setup_media_remote, "_is_up_to_date", lambda _lnk, _vbs: True)
    child_command = [sys.executable, "-c", "import time; time.sleep(60)"] + ([str(exe_path)] if current_target else [])
    with subprocess.Popen(child_command) as child:
        try:
            deadline = time.monotonic() + 5
            while True:
                observed = psutil.Process(child.pid)
                if observed.exe() == str(pathlib.Path(sys.executable).resolve()) and observed.cmdline() == child_command:
                    break
                assert child.poll() is None and time.monotonic() < deadline, (
                    "子プロセスの起動状態を観測できない。child.poll()、observed.exe()、observed.cmdline()を"
                    "child_commandと比較して、子の早期終了と実行体・引数の不一致を切り分ける。"
                )
                time.sleep(0.01)

            stale = psutil.Process(child.pid)
            monkeypatch.setattr(stale, "_create_time", 0.0)
            monkeypatch.setattr(stale, "_ident", (child.pid, 0.0))
            monkeypatch.setattr(stale, "_exe", "/previous-generation/other" if current_target else str(exe_path))
            monkeypatch.setitem(vars(psutil)["_pmap"], child.pid, stale)
            real_process_iter = psutil.process_iter

            def own_process(*args: typing.Any, **kwargs: typing.Any) -> list[psutil.Process]:
                return [item for item in real_process_iter(*args, **kwargs) if item.pid == child.pid]

            monkeypatch.setattr(psutil, "process_iter", own_process)
            launched: list[list[str]] = []

            def fake_start(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                launched.append(command)
                return _ok()

            monkeypatch.setattr(setup_media_remote.common, "run_subprocess", fake_start)

            outcome = setup_media_remote.run()

            assert outcome.failure is None
            assert len(launched) == 2
            assert all("-EncodedCommand" in command for command in launched)
            if current_target:
                child.wait(timeout=10)
            else:
                assert child.poll() is None
        finally:
            child.kill()


@pytest.mark.usefixtures("startup_dir")
def test_resume_without_executable_fails_and_keeps_marker(exe_path: pathlib.Path) -> None:
    """更新が止めたのに実行ファイルがなく起動できない回は、失敗として目印を残す。  pyfltr: allow-comment"""
    exe_path.unlink()
    marker = _mark_stopped()

    with pytest.raises(OSError, match="再開できない"):
        setup_media_remote.resume_stopped()
    assert marker.exists()


_SCHEDULER = """
$started = $false
$ticks = 0
function Get-CimInstance($class, $Filter) {
    if ($Filter -match 'explorer') { return [pscustomobject]@{SessionId=2; Sid='me'} }
    if ($mode -eq 'existing' -or ($started -and $ticks -gt 0 -and ($mode -eq 'delayed' -or $ticks -eq 1))) {
        [pscustomobject]@{ProcessId=9; ExecutablePath=$exe; SessionId=2; Sid='me'; CommandLine='remote serve'}
    }
    [pscustomobject]@{ProcessId=1; ExecutablePath=$exe; SessionId=2; Sid='other'; CommandLine='remote serve'}
    [pscustomobject]@{ProcessId=2; ExecutablePath=$exe; SessionId=3; Sid='me'; CommandLine='remote serve'}
    [pscustomobject]@{ProcessId=3; ExecutablePath='other'; SessionId=2; Sid='me'; CommandLine='remote serve'}
    [pscustomobject]@{ProcessId=4; ExecutablePath=$exe; SessionId=2; Sid='me'; CommandLine='remote status'}
}
function Invoke-CimMethod($InputObject) { [pscustomobject]@{Sid=$InputObject.Sid; ReturnValue=0} }
function New-ScheduledTaskAction {}
function New-ScheduledTaskPrincipal {}
function New-ScheduledTaskSettingsSet {}
function Register-ScheduledTask {}
function Start-ScheduledTask { $script:started = $true; [Console]::WriteLine('start') }
function Get-ScheduledTask { throw 'task disappeared' }
function Get-ScheduledTaskInfo { throw 'task disappeared' }
function Unregister-ScheduledTask { [Console]::WriteLine('cleanup') }
function Start-Sleep { if (++$script:ticks -gt 4) { throw 'no matching process' } }
"""


@pytest.mark.parametrize("mode", ["existing", "delayed", "early_exit"])
@pytest.mark.usefixtures("startup_dir")
def test_resume_checks_interactive_process_not_temporary_task(
    monkeypatch: pytest.MonkeyPatch, exe_path: pathlib.Path, vbs_path: pathlib.Path, mode: str
) -> None:
    shell = shutil.which("powershell" if os.name == "nt" else "pwsh")
    if not shell:
        pytest.skip("PowerShell未導入")
    marker = _mark_stopped()
    vbs_path.parent.mkdir(parents=True)
    vbs_path.touch()
    events: list[str] = []
    monkeypatch.setattr(setup_media_remote, "_stop_running", lambda _: events.append("stop"))
    monkeypatch.setattr(setup_media_remote, "_cleanup_stale_tasks", lambda _: None)

    def run_script(script: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
        script = script.replace(
            "[System.Security.Principal.WindowsIdentity]::GetCurrent()",
            "[pscustomobject]@{User=@{Value='me'};Name='test'}",
        )
        source = f"$mode='{mode}'; $exe='{str(exe_path).replace("'", "''")}'\n" + _SCHEDULER + script
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.b64encode(source.encode("utf-16le")).decode()],
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=timeout,
        )
        events.extend(result.stdout.splitlines())
        return result

    monkeypatch.setattr(setup_media_remote, "_run_powershell", run_script)
    if mode == "early_exit":
        with pytest.raises(OSError, match="no matching process"):
            setup_media_remote.resume_stopped()
        assert marker.exists()
    else:
        assert setup_media_remote.resume_stopped()
        assert not marker.exists()
        assert not setup_media_remote.resume_stopped()
    assert events == ([] if mode == "existing" else ["start", "cleanup"])


@pytest.mark.usefixtures("startup_dir")
def test_resume_on_other_hosts_only_clears_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_media_remote.host_roles.socket, "gethostname", lambda: "euryale")
    marker = _mark_stopped()
    monkeypatch.setattr(setup_media_remote, "_start", lambda *_args: pytest.fail("起動しない"))
    assert not setup_media_remote.resume_stopped()
    assert not marker.exists()
