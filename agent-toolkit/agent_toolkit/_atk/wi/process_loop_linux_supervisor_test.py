import contextlib
import os
import pathlib
import signal
import socket
import subprocess
import sys
import time
from unittest.mock import MagicMock

import pytest

from agent_toolkit._atk.wi import process_loop_cli_monitor
from agent_toolkit._atk.wi import process_loop_linux_supervisor as supervision
from agent_toolkit._common import process_loop_session, process_tree, session_registry

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linuxのsubreaper")


@pytest.mark.parametrize("response", [TimeoutError("read timeout"), b"", b"launch missing executable"])
def test_only_proven_unstarted_engine_can_use_launch_retry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, response: bytes | TimeoutError
) -> None:
    parent = MagicMock(spec=socket.socket)
    child = MagicMock(spec=socket.socket)
    child.fileno.return_value = 9
    if isinstance(response, TimeoutError):
        parent.recv.side_effect = response
    else:
        parent.recv.return_value = response
    monkeypatch.setattr(socket, "socketpair", lambda **_kwargs: (parent, child))
    supervisor = MagicMock()
    supervisor.pid = 4321
    supervisor.wait.return_value = 1
    popen = MagicMock(return_value=supervisor)
    monkeypatch.setattr(subprocess, "Popen", popen)
    residuals: list[process_tree.ReclaimError] = []
    proven_unstarted = response == b"launch missing executable"
    with pytest.raises(OSError if proven_unstarted else process_tree.ReclaimError) as error:
        process_loop_cli_monitor.run_cli_session(
            ["isolated-engine"],
            {process_loop_session.ONCE_ENV: "1"},
            tmp_path,
            orchestrator="agy",
            on_residual=residuals.append,
        )
    popen.assert_called_once()
    assert residuals == ([] if proven_unstarted else [error.value])
    assert ("missing executable" if proven_unstarted else "監督PID 4321") in str(error.value)


def test_publication_uses_original_engine_generation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start = process_loop_cli_monitor.startup_identity
    monkeypatch.setattr(start, "read", lambda _env: {"session_id": "fixture-engine", "host": "agy", "cwd": str(tmp_path)})
    monkeypatch.setattr(start, "acknowledge", lambda _env: None)
    started: list[session_registry.ProcessIdentity] = []
    published: list[session_registry.ProcessIdentity] = []
    resolve = session_registry.ProcessIdentity.of

    def identify(pid: int) -> session_registry.ProcessIdentity | None:
        return session_registry.ProcessIdentity(pid, started[0].create_time + 1.0) if started else resolve(pid)

    def publish(_session: str, *, processes: tuple[session_registry.ProcessIdentity, ...], **_kwargs: object) -> None:
        published.extend(processes)

    monkeypatch.setattr(session_registry, "owner_process", lambda: None)
    monkeypatch.setattr(session_registry.ProcessIdentity, "of", identify)
    monkeypatch.setattr(session_registry, "publish", publish)
    outcome = process_loop_cli_monitor.run_cli_session(
        [sys.executable, "-c", "pass"],
        {process_loop_session.ONCE_ENV: "1"},
        tmp_path,
        orchestrator="agy",
        on_process_started=started.append,
    )
    assert outcome.returncode == 0
    assert len(started) == 1
    assert published == started


def test_process_loop_reports_engine_without_enumerating(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "pid"
    argv = [
        sys.executable,
        "-c",
        "import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(1.1)",
        str(output),
    ]

    def unexpected_scan(*_args: object, **_kwargs: object) -> None:
        pytest.fail("稼働中の子孫を列挙した")

    monkeypatch.setattr(process_tree, "collect_descendants", unexpected_scan)
    started: list[session_registry.ProcessIdentity] = []
    outcome = process_loop_cli_monitor.run_cli_session(
        argv,
        {process_loop_session.ONCE_ENV: "1"},
        tmp_path,
        orchestrator="agy",
        on_process_started=started.append,
    )
    assert outcome.returncode == 0
    assert [item.pid for item in started] == [int(output.read_text(encoding="ascii"))]


def test_release_preserves_exit_status_and_pid(tmp_path: pathlib.Path) -> None:
    output = tmp_path / "pid"
    argv = [sys.executable, "-c", "import os; print(os.getpid(), flush=True); raise SystemExit(7)"]
    with (
        output.open("wb") as stream,
        supervision.LinuxSupervisor.launch(argv, env=dict(os.environ), cwd=tmp_path, stdout=stream) as owned,
    ):
        assert owned
        owned.acknowledge_identity()
        assert owned.wait(2) == 7
        assert int(output.read_text(encoding="ascii")) == owned.pid
        owned.finish()


def test_release_does_not_stop_a_live_grandchild(tmp_path: pathlib.Path) -> None:
    output = tmp_path / "child"
    release = tmp_path / "release"
    done = tmp_path / "done"
    child = (
        "from pathlib import Path; import time, sys; "
        "\nwhile not Path(sys.argv[1]).exists(): time.sleep(0.01)"
        "\nPath(sys.argv[2]).touch()"
    )
    engine = (
        "import subprocess, sys; "
        f"child = subprocess.Popen([sys.executable, '-c', {child!r}, *sys.argv[1:]], start_new_session=True); "
        "print(child.pid, flush=True)"
    )
    argv = [sys.executable, "-c", engine, str(release), str(done)]
    with (
        output.open("wb") as stream,
        supervision.LinuxSupervisor.launch(argv, env=dict(os.environ), cwd=tmp_path, stdout=stream) as owned,
    ):
        assert owned
        owned.acknowledge_identity()
        assert owned.wait(2) == 0
        pid = int(output.read_text(encoding="ascii"))
        try:
            owned.finish()
            os.kill(pid, 0)
        finally:
            release.touch()
        deadline = time.monotonic() + 2
        while not done.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)


@pytest.mark.parametrize("exit_before_stop", [False, True])
@pytest.mark.parametrize("explicit_stop", [False, True])
def test_reclaims_descendant_in_another_session(tmp_path: pathlib.Path, exit_before_stop: bool, explicit_stop: bool) -> None:
    output = tmp_path / "grandchild"
    grandchild = "import time; time.sleep(60)"
    engine = (
        "import subprocess, sys, time; "
        f"child = subprocess.Popen([sys.executable, '-c', {grandchild!r}], start_new_session=True); "
        "print(child.pid, flush=True); " + ("raise SystemExit(0)" if exit_before_stop else "time.sleep(60)")
    )
    argv = [sys.executable, "-c", engine]
    fd = None
    try:
        with (
            output.open("wb") as stream,
            supervision.LinuxSupervisor.launch(argv, env=dict(os.environ), cwd=tmp_path, stdout=stream) as owned,
        ):
            assert owned
            owned.acknowledge_identity()
            expires = time.monotonic() + 5
            while not (pid := output.read_text(encoding="ascii").strip()):
                assert time.monotonic() < expires
                time.sleep(0.01)
            fd = os.pidfd_open(int(pid))
            if exit_before_stop:
                assert owned.wait(2) == 0
            else:
                with pytest.raises(subprocess.TimeoutExpired):
                    owned.wait(0.02)
            if explicit_stop:
                owned.stop()
        assert not pathlib.Path(f"/proc/{pid}").exists()
    finally:
        if fd is not None:
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            os.close(fd)
