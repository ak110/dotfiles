import collections
import json
import os
import pathlib
import stat
import subprocess
import sys
import time
from typing import Any

import atk_sandbox
import psutil
import pytest
from agent_toolkit._common import isolated_environment, storage_locations

pytestmark = pytest.mark.usefixtures("own_process_tree")

_STATE = {
    "evidence": "",
    "repository": "",
    "atk_scripts": "",
    "uv_cache_dir": "/uv-cache",
    "uv_python_dir": "/uv-python",
    "MISE_CONFIG_DIR": "/mise/config",
    "MISE_DATA_DIR": "/mise/data",
    "MISE_STATE_DIR": "/mise/state",
    "MISE_CACHE_DIR": "/mise/cache",
}


def _scratch(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    scratch = tmp_path / "sandbox"
    evidence = tmp_path / "evidence"
    for path in (scratch / "work", scratch / "home", evidence):
        path.mkdir(parents=True)
    state = {**_STATE, "evidence": str(evidence), "atk_scripts": str(tmp_path / "scripts")}
    (scratch / "sandbox.json").write_text(json.dumps(state), encoding="utf-8")
    return scratch, evidence


def test_environment_uses_isolation_definition_from_an_empty_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch, _ = _scratch(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_UNKNOWN_FOR_SANDBOX", "parent")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    variables = atk_sandbox.environment(scratch, {**_STATE, "atk_scripts": str(tmp_path / "scripts")})
    expected = isolated_environment.directory_variables(pathlib.Path(os.path.realpath(scratch)))
    assert {name: variables[name] for name in expected} == expected
    assert set(isolated_environment.development_session_names(variables)) <= {
        storage_locations.PRIVATE_NOTES_ENV,
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
    }
    assert "AGENT_TOOLKIT_UNKNOWN_FOR_SANDBOX" not in variables
    assert "CLAUDE_CODE_SESSION_ID" not in variables
    assert variables["PATH"].split(os.pathsep)[0] == str(tmp_path / "scripts")


@pytest.mark.parametrize("exit_code", [0, 7])
def test_run_records_output_and_exit_code(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], exit_code: int) -> None:
    scratch, evidence = _scratch(tmp_path)
    code = (
        "import os, sys; print(os.environ['HOME' if os.name != 'nt' else 'USERPROFILE']); "
        + f"print('err', file=sys.stderr); sys.exit({exit_code})"
    )
    status, prefix = atk_sandbox.run(scratch, "probe", [sys.executable, "-c", code])
    assert status == exit_code
    assert prefix == evidence / "01-probe"
    home = str(pathlib.Path(os.path.realpath(scratch)) / "home")
    assert (evidence / "01-probe.out").read_text(encoding="utf-8").splitlines() == [home]
    assert (evidence / "01-probe.err").read_text(encoding="utf-8").strip() == "err"
    assert (evidence / "01-probe.rc").read_text(encoding="utf-8").strip() == str(exit_code)
    assert home in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="シンボリックリンクの作成に権限が要る")
@pytest.mark.parametrize("escape", [".local/bin/claude", ".claude", ".local/share"])
def test_run_refuses_links_out_of_sandbox(tmp_path: pathlib.Path, escape: str) -> None:
    scratch, evidence = _scratch(tmp_path)
    foreign = tmp_path / "other-home"
    foreign.mkdir()
    link = scratch / "home" / escape
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(foreign)
    with pytest.raises(atk_sandbox.SandboxError, match="検証領域の外を指す保存先"):
        atk_sandbox.run(scratch, "escape", [sys.executable, "-c", "pass"])
    assert not list(evidence.iterdir())


def _wait_until_exec_publishes_home(child: subprocess.Popen[bytes], home: str) -> None:
    while (observed := psutil.Process(child.pid).environ()).get("HOME") != home:
        assert child.poll() is None, (
            "Popenの直後はexecの途中で子の環境が空か親の値に見えうるが、期限内に隔離のHOMEが現れない: "
            f"HOME={observed.get('HOME')!r}, 終了コード={child.poll()}"
        )
        time.sleep(0.01)


def test_remaining_processes_detects_only_sandbox_home(tmp_path: pathlib.Path) -> None:
    scratch, _ = _scratch(tmp_path)
    home = str(pathlib.Path(os.path.realpath(scratch)) / "home")
    environment = {**os.environ, "HOME": home, "USERPROFILE": home}
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=environment)
    try:
        _wait_until_exec_publishes_home(child, home)
        assert child.pid in [process.pid for process in atk_sandbox.remaining_processes(scratch)]
        assert child.pid not in [process.pid for process in atk_sandbox.remaining_processes(tmp_path / "other")]
        assert atk_sandbox.cleanup(scratch) == 1
        assert scratch.exists()
    finally:
        child.kill()
        child.wait(timeout=30)
    assert atk_sandbox.cleanup(scratch) == 0
    assert not scratch.exists()


def test_cleanup_removes_read_only_files(tmp_path: pathlib.Path) -> None:
    scratch, _ = _scratch(tmp_path)
    objects = scratch / "notes-remote.git" / "objects" / "25"
    objects.mkdir(parents=True)
    packed = objects / "5b0c7d0b"
    packed.write_bytes(b"object")
    packed.chmod(stat.S_IREAD)
    assert atk_sandbox.cleanup(scratch) == 0
    assert not scratch.exists()


def test_setup_rejects_non_empty_scratch_and_evidence_inside(tmp_path: pathlib.Path) -> None:
    scratch = tmp_path / "scratch"
    (scratch / "left").mkdir(parents=True)
    with pytest.raises(atk_sandbox.SandboxError, match="空のディレクトリ"):
        atk_sandbox.setup(scratch, tmp_path)
    empty = tmp_path / "empty"
    (empty).mkdir()
    with pytest.raises(atk_sandbox.SandboxError, match="作業領域の外"):
        atk_sandbox.setup(empty, empty)


def _report_child_wait(pid: int) -> None:
    print(f"sandbox child={pid} cpus={os.process_cpu_count()} loadavg={psutil.getloadavg()}", file=sys.stderr)
    for resource in ("cpu", "io", "memory"):
        try:
            pressure = (pathlib.Path("/proc/pressure") / resource).read_text(encoding="ascii")
            print(f"{resource} pressure: {pressure.strip()}", file=sys.stderr)
        except OSError as error:
            print(error, file=sys.stderr)
    root = psutil.Process(pid)
    processes = [root, *root.children(recursive=True)]
    for process in processes:
        try:
            args = process.cmdline()
            stages = [arg for arg in args if arg in {"run", "--prepare-if-missing", "sync", "info", "wi", "config"}]
            print(
                f"pid={process.pid} ppid={process.ppid()} {process.name()} {stages} {process.status()} "
                f"age={time.time() - process.create_time():.2f}s {process.cpu_times()} {process.io_counters()}",
                file=sys.stderr,
            )
            tasks = pathlib.Path("/proc") / str(process.pid) / "task"
            waits = collections.Counter(path.read_text(encoding="ascii").strip() for path in tasks.glob("*/wchan"))
            print(f"wchan={dict(waits)}", file=sys.stderr)
            connections = [(c.status, c.raddr.port if c.raddr else None) for c in process.net_connections()]
            print(f"network (status, remote port)={connections}", file=sys.stderr)
            files = process.open_files()
            for suffix in (".lock", ".prepare-lock"):
                print(f"open {suffix} files={sum(f.path.endswith(suffix) for f in files)}", file=sys.stderr)
        except (OSError, psutil.Error, ValueError, RuntimeError) as error:
            print(f"pid={process.pid}: {error}", file=sys.stderr)
    pids = {str(process.pid) for process in processes}
    for line in pathlib.Path("/proc/locks").read_text(encoding="ascii").splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[-4] in pids:
            print(f"/proc/locks: {line}", file=sys.stderr)


def _diagnose_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    communicate = subprocess.Popen.communicate

    def report_before_kill(process: subprocess.Popen[Any], *args: Any, **kwargs: Any) -> tuple[Any, Any]:
        try:
            return communicate(process, *args, **kwargs)
        except pytest.fail.Exception:
            try:
                _report_child_wait(process.pid)
            except (OSError, psutil.Error) as error:
                print(error, file=sys.stderr)
            raise

    monkeypatch.setattr(subprocess.Popen, "communicate", report_before_kill)


@pytest.mark.windows
@pytest.mark.real_host
@pytest.mark.cpu_limit(
    30.0, reason="作業ツリーのatkを隔離環境で準備から実行まで起動する通し試験（依存は共有キャッシュから入れる）。"
)
def test_sandbox_atk_writes_only_isolated_private_notes(
    tmp_path: pathlib.Path,
    share_package_caches: None,
    share_mise_storage: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del share_package_caches, share_mise_storage
    if sys.platform == "linux":
        _diagnose_timeout(monkeypatch)
    monkeypatch.setattr(atk_sandbox, "_SYNC_WAIT_SECONDS", float("inf"))
    outside = pathlib.Path(os.environ[storage_locations.PRIVATE_NOTES_ENV])
    outside.mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    assert atk_sandbox.setup(scratch, evidence) == 0
    assert atk_sandbox.doctor(scratch) == 0
    body = tmp_path / "body.md"
    body.write_text("# 隔離の確認\n\n本文\n", encoding="utf-8")
    assert atk_sandbox.run(scratch, "config-set", ["atk", "config", "set", "claude_code_mode", "false"])[0] == 0
    status, _ = atk_sandbox.run(
        scratch,
        "wi-add",
        ["atk", "wi", "add", "--target-repo", "https://github.com/example/sandbox-probe.git", "--body-file", str(body)],
    )
    captured = capsys.readouterr()
    assert status == 0 and "残っている" not in captured.err, captured
    notes = pathlib.Path(os.path.realpath(scratch)) / "private-notes"
    assert (notes / "atk-config.json").is_file()
    assert list(notes.rglob("[0-9]*-[0-9][0-9][0-9].md"))
    assert not list(outside.iterdir())
    deadline = time.monotonic() + 30
    while atk_sandbox.remaining_processes(scratch) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert atk_sandbox.cleanup(scratch) == 0


def _start(tmp_path: pathlib.Path, scratch: pathlib.Path, name: str, seconds: float) -> subprocess.Popen[bytes]:
    home = str(pathlib.Path(os.path.realpath(scratch)) / "home")
    script = tmp_path / f"{name}.py"
    script.write_text(f"import time; time.sleep({seconds})", encoding="utf-8")
    child = subprocess.Popen([sys.executable, str(script)], env={**os.environ, "HOME": home, "USERPROFILE": home})
    _wait_until_exec_publishes_home(child, home)
    return child


@pytest.mark.skipif(sys.platform == "win32", reason="子の環境に渡したHOMEで、起動の完了を確かめる")
def test_run_waits_for_the_background_sync_and_names_other_processes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch, _ = _scratch(tmp_path)
    foreground = [sys.executable, "-c", "pass"]
    sync = _start(tmp_path, scratch, atk_sandbox._SYNC_MODULE, 60)
    children = [sync]
    read_cmdline = psutil.Process.cmdline
    reads = 0

    def cmdline(process: psutil.Process) -> list[str]:
        nonlocal reads
        if process.pid == sync.pid:
            reads += 1
            if reads == 2:
                return []
            if reads == 3:
                sync.kill()
                sync.wait(timeout=30)
        return read_cmdline(process)

    try:
        monkeypatch.setattr(psutil.Process, "cmdline", cmdline)
        atk_sandbox.run(scratch, "sync", foreground)
        assert reads == 3, "引数が空になった同期の終わりを待たない"
        assert "残っている" not in capsys.readouterr().err

        monkeypatch.setattr(atk_sandbox, "_SYNC_WAIT_SECONDS", 0.0)
        names = ("resident-server", atk_sandbox._SYNC_MODULE)
        left = [_start(tmp_path, scratch, name, 60) for name in names]
        children += left
        atk_sandbox.run(scratch, "resident", foreground)
        shown = capsys.readouterr().err
        for child, name in zip(left, ("resident-server.py", atk_sandbox._SYNC_MODULE), strict=True):
            (line,) = [line for line in shown.splitlines() if line.startswith(f"残存PID: {child.pid}（")]
            assert name in line
    finally:
        for child in children:
            child.kill()
            child.wait(timeout=30)
