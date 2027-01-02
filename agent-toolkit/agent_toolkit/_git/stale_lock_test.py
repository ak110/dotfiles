import json
import os
import pathlib
import subprocess
import sys
import time
from unittest import mock

import psutil
import pytest

from agent_toolkit._git import stale_lock
from agent_toolkit._testing import git_repository

_DEAD_OWNER_PID = 2**22 + 12345


@pytest.fixture(autouse=True)
def _fast_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.02)
    monkeypatch.setattr(stale_lock, "POLL_MAX_SECONDS", 0.05)


def _context() -> stale_lock.LockContext:
    return stale_lock.LockContext(
        git_operation=lambda: False,
        scan_git=lambda: stale_lock.ProcessScan(()),
        scan_updaters=lambda: stale_lock.ProcessScan(()),
    )


def _lock_with_record(tmp_path: pathlib.Path, *, pid: int, create_time: float) -> pathlib.Path:
    lock = tmp_path / "index.lock"
    lock.write_bytes(b"")
    status = lock.stat()
    (tmp_path / stale_lock.RECORD_NAME).write_text(
        json.dumps(
            {
                "format": stale_lock.RECORD_FORMAT,
                "pid": pid,
                "create_time": create_time,
                "host": stale_lock.socket.gethostname(),
                "index": str(tmp_path / "index"),
                "lock_dev": status.st_dev,
                "lock_ino": status.st_ino,
            }
        ),
        encoding="utf-8",
    )
    return lock


def _acquire(tmp_path: pathlib.Path, wait_seconds: float) -> os.stat_result:
    return stale_lock.acquire(tmp_path / "index.lock", index=tmp_path / "index", context=_context(), wait_seconds=wait_seconds)


def test_acquire_refuses_lock_replaced_just_before_removal(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    lock = _lock_with_record(tmp_path, pid=_DEAD_OWNER_PID, create_time=1.0)
    judged = lock.stat().st_mtime_ns
    original_rename = os.rename

    def replace_then_rename(source: os.PathLike[str], destination: os.PathLike[str]) -> None:
        os.unlink(source)
        pathlib.Path(source).write_bytes(b"other")
        os.utime(source, ns=(judged + 10**9, judged + 10**9))
        original_rename(source, destination)

    monkeypatch.setattr(stale_lock.os, "rename", replace_then_rename)

    with pytest.raises(stale_lock.LockBusy):
        _acquire(tmp_path, wait_seconds=0)

    assert lock.read_bytes() == b"other"
    assert not list(tmp_path.glob("index.lock.reclaim-*"))


def test_reclaim_exclusion_follows_owner_lifetime(tmp_path: pathlib.Path) -> None:
    lock = _lock_with_record(tmp_path, pid=_DEAD_OWNER_PID, create_time=1.0)
    ready = tmp_path / "ready"
    holder = tmp_path / "holder.py"
    holder.write_text(
        "import pathlib, sys, time\n"
        f"sys.path.insert(0, {str(pathlib.Path(stale_lock.__file__).parents[2])!r})\n"
        "from agent_toolkit._common import file_lock\n"
        "handle = (pathlib.Path(sys.argv[1]) / 'update-dotfiles-index-reclaim.lock').open('a+b')\n"
        "file_lock.acquire_lock(handle, blocking=False)\n"
        "pathlib.Path(sys.argv[2]).touch()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    with subprocess.Popen(
        [sys.executable, str(holder), str(tmp_path), str(ready)], stderr=subprocess.PIPE, text=True
    ) as process:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists():
                assert process.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.02)
            with pytest.raises(stale_lock.LockBusy):
                _acquire(tmp_path, wait_seconds=0.3)
            assert lock.read_bytes() == b""
        finally:
            process.kill()
            process.communicate()

    _acquire(tmp_path, wait_seconds=5)

    assert lock.exists()
    assert json.loads((tmp_path / stale_lock.RECORD_NAME).read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_acquire_discards_interrupted_reclaim_leftover_and_reports_it_while_busy(tmp_path: pathlib.Path) -> None:
    leftover = tmp_path / "index.lock.reclaim-1-2"
    leftover.write_bytes(b"")
    lock = _lock_with_record(tmp_path, pid=os.getpid(), create_time=psutil.Process().create_time())

    with pytest.raises(stale_lock.LockBusy) as busy:
        _acquire(tmp_path, wait_seconds=0.1)

    assert leftover.name in busy.value.diagnosis.alternates
    assert leftover.exists()
    lock.unlink()
    _lock_with_record(tmp_path, pid=_DEAD_OWNER_PID, create_time=1.0)

    _acquire(tmp_path, wait_seconds=5)

    assert not leftover.exists()
    assert (tmp_path / "index.lock").exists()


class _FakeProcess:
    def __init__(self, pid: int, name: str, cmdline: list[str]) -> None:
        self.pid = pid
        self.info = {"name": name, "cmdline": cmdline, "create_time": 1.0}

    def username(self) -> str:
        return psutil.Process().username()

    def environ(self) -> dict[str, str]:
        return {}

    def cwd(self) -> str:
        return "C:\\repo"


@pytest.mark.parametrize(
    ("name", "cmdline", "detected"),
    [
        ("python.exe", ["C:\\Python\\python.exe", "C:\\dotfiles\\libexec\\update_dotfiles_job.py", "--worker", "job-1"], True),
        ("uv.exe", ["C:\\Users\\a\\uv.exe", "run", "C:\\dotfiles\\libexec\\update_dotfiles.py"], True),
        ("Python.EXE", ["C:\\Python\\Python.EXE", "C:\\dotfiles\\libexec\\UPDATE_DOTFILES.PY"], True),
        ("update-dotfiles.exe", ["C:\\bin\\update-dotfiles.exe"], True),
        ("python.exe", ["C:\\Python\\python.exe", "C:\\work\\other.py"], False),
        ("python.exe", ["C:\\Python\\python.exe", "C:\\work\\update_dotfiles_other.py"], False),
    ],
)
def test_updater_scan_understands_windows_command_lines(
    monkeypatch: pytest.MonkeyPatch, name: str, cmdline: list[str], detected: bool
) -> None:
    fake = _FakeProcess(4321, name, cmdline)
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([fake]))

    scan = stale_lock.scan_update_dotfiles_processes()

    assert bool(scan.processes) == detected
    assert not scan.indeterminate


@pytest.mark.parametrize(
    ("name", "cmdline"),
    [("python", ["python", "/home/b/dotfiles/libexec/update_dotfiles.py"]), ("python", None), (None, None)],
    ids=["running", "unreadable", "hidden-name"],
)
@pytest.mark.parametrize(
    ("owner", "verdict"),
    [("another-user", "orphan"), (psutil.AccessDenied(4321), "orphan"), (None, "kept")],
    ids=["another-user", "hidden-owner", "own"],
)
def test_only_own_updater_keeps_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    name: str | None,
    cmdline: list[str] | None,
    owner: str | psutil.Error | None,
    verdict: str,
) -> None:
    lock = tmp_path / "index.lock"
    lock.touch()
    process = mock.Mock(pid=4321, info={"name": name, "cmdline": cmdline, "create_time": 1.0})
    process.username.side_effect = [owner or psutil.Process().username()]
    monkeypatch.setattr(stale_lock.psutil.Process, "parent", mock.Mock(side_effect=psutil.AccessDenied(1)))
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([process]))

    assessment = stale_lock.assess(lock, stale_lock.LockContext(lambda: False, stale_lock.ProcessScan))

    own_verdict = "scan-unknown" if cmdline is None else "updater-active"
    assert assessment.verdict == (own_verdict if verdict == "kept" else verdict)
    assert assessment.reclaimable == (verdict == "orphan")


@pytest.mark.real_host
@pytest.mark.parametrize(
    ("start", "options", "location", "outer"),
    [
        (".", [], {}, False),
        (".", ["--attr-source", "HEAD"], {}, False),
        (".", ["--attr-source=HEAD"], {}, False),
        ("..", ["-C", "repo"], {}, False),
        ("sub", ["-C", ".."], {}, False),
        ("..", ["-C", "repo", "-C", "sub"], {}, False),
        ("..", ["-C", "repo", "--git-dir=.git"], {}, False),
        ("..", ["-C", "repo", "--git-dir", ".git"], {}, False),
        ("sub", ["--git-dir=../.git", "--work-tree=.."], {}, False),
        ("sub", [], {"GIT_DIR": "../.git", "GIT_WORK_TREE": ".."}, False),
        ("..", ["--git-dir=repo/.git", "--work-tree=repo"], {}, False),
        ("..", ["--git-dir", "repo/.git", "--work-tree", "separate"], {}, False),
        ("sub", ["--git-dir=../.git", "--work-tree=.."], {}, True),
        ("sub", [], {"GIT_DIR": "../.git", "GIT_WORK_TREE": ".."}, True),
    ],
)
def test_running_git_keeps_lock_however_its_repository_is_named(
    tmp_path: pathlib.Path, start: str, options: list[str], location: dict[str, str], outer: bool
) -> None:
    if outer:
        git_repository.init_repository(tmp_path, files={"outer": "本文"}, commit_message="外側")
    (tmp_path / "separate").mkdir()
    repo = tmp_path / "repo"
    git_repository.init_repository(repo, files={"a": "本文", "sub/b": "本文"}, commit_message="初版")
    lock = repo / ".git/index.lock"
    lock.touch()
    context = stale_lock.command_context(lock, repo)
    # `cat-file`は作業ツリーを要らないため、外から始めると作業ツリーへ移らない。 pyfltr: allow-comment(外部制約)
    with subprocess.Popen(
        ["git", *options, "check-ignore", "--stdin", "--verbose", "--non-matching"],
        cwd=repo / start,
        env={**os.environ, **location},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as running:
        assert running.stdin is not None and running.stdout is not None
        running.stdin.write(b"a\n")
        running.stdin.flush()
        assert running.stdout.readline()
        assert running.pid in {item.pid for item in context.scan_git().processes}
        running.stdin.close()
        running.stdout.read()
    assert running.pid not in {item.pid for item in context.scan_git().processes}


@pytest.mark.real_host
@pytest.mark.parametrize(
    ("options", "location"),
    [([], {}), (["--git-dir=.git"], {}), (["--git-dir=.git", "--work-tree=."], {}), ([], {"GIT_DIR": ".git"})],
)
def test_git_in_another_repository_does_not_keep_lock(
    tmp_path: pathlib.Path, options: list[str], location: dict[str, str]
) -> None:
    repo, other = (
        git_repository.init_repository(tmp_path / name, files={"a": "本文"}, commit_message="初版")
        for name in ("repo", "other")
    )
    lock = repo / ".git/index.lock"
    lock.touch()
    with subprocess.Popen(
        ["git", *options, "cat-file", "--batch"],
        cwd=other,
        env={**os.environ, **location},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as running:
        assert running.stdin is not None and running.stdout is not None
        running.stdin.write(b"HEAD\n")
        running.stdin.flush()
        assert running.stdout.readline()
        assert running.pid not in {item.pid for item in stale_lock.command_context(lock, repo).scan_git().processes}
        running.stdin.close()
        running.stdout.read()


@pytest.mark.real_host
def test_git_outside_any_repository_does_not_keep_lock(tmp_path: pathlib.Path) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"a": "本文"}, commit_message="初版")
    lock = repo / ".git/index.lock"
    lock.touch()
    with subprocess.Popen(
        ["git", "hash-object", "--stdin"], cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as running:
        assert running.pid not in {item.pid for item in stale_lock.command_context(lock, repo).scan_git().processes}
        running.communicate(b"")


@pytest.mark.real_host
@pytest.mark.skipif(sys.platform == "win32", reason="Git for WindowsにはUnixソケットの認証デーモンがない")
@pytest.mark.parametrize("location", [{"GIT_DIR": ".git"}, {"GIT_DIR": ".git", "GIT_WORK_TREE": "."}])
def test_credential_daemon_left_by_another_repository_does_not_keep_lock(
    tmp_path: pathlib.Path, tmp_path_factory: pytest.TempPathFactory, location: dict[str, str]
) -> None:
    repo, other = (
        git_repository.init_repository(tmp_path / name, files={"a": "本文"}, commit_message="初版")
        for name in ("repo", "other")
    )
    lock = repo / ".git/index.lock"
    lock.touch()
    sockets = tmp_path_factory.mktemp("c")
    sockets.chmod(0o700)
    with subprocess.Popen(
        ["git", "credential-cache--daemon", str(sockets / "s")],
        cwd=other,
        env={**os.environ, **location},
        stdout=subprocess.PIPE,
    ) as daemon:
        try:
            assert daemon.stdout is not None and daemon.stdout.readline() == b"ok\n"
            assert pathlib.Path(psutil.Process(daemon.pid).cwd()) == sockets.resolve()
            assert daemon.pid not in {item.pid for item in stale_lock.command_context(lock, repo).scan_git().processes}
        finally:
            daemon.terminate()


def test_git_scan_understands_windows_command_line(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    fake = _FakeProcess(4321, "git.exe", ["C:\\Program Files\\Git\\cmd\\git.exe", "-C", "C:\\repo", "-c", "a=b", "commit"])
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([fake]))
    queries: list[list[str]] = []

    def fake_run(args: list[str], *_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        queries.append(args)
        return subprocess.CompletedProcess(args, 0, f"{tmp_path.resolve()}\n", "")

    monkeypatch.setattr(stale_lock.command, "run", fake_run)

    scan = stale_lock.scan_git_processes(stale_lock.Target(tmp_path.resolve()), probe_cwd=tmp_path)

    assert [(item.pid, item.name) for item in scan.processes] == [(4321, "git.exe")]
    assert queries == [["-C", "C:\\repo", "-c", "a=b", "rev-parse", "--absolute-git-dir"]]


@pytest.mark.parametrize(
    ("owner", "remaining", "indeterminate"),
    [
        (None, [], False),
        (None, psutil.ZombieProcess(4321), False),
        (None, ["git", "gc"], True),
        (None, psutil.AccessDenied(4321), True),
        ("another-user", ["git", "gc"], False),
        (psutil.AccessDenied(4321), ["git", "gc"], False),
    ],
    ids=["exiting", "ended", "own-running", "own-unreadable", "another-user", "hidden-owner"],
)
def test_git_scan_is_unsure_only_about_own_running_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    owner: str | psutil.Error | None,
    remaining: list[str] | psutil.Error,
    indeterminate: bool,
) -> None:
    process = mock.Mock(pid=4321, info={"name": "git", "cmdline": ["git", "gc"]})
    process.username.side_effect = [owner or psutil.Process().username()]
    process.cwd.return_value = str(tmp_path)
    process.environ.side_effect = psutil.AccessDenied(4321)
    process.cmdline.side_effect = [remaining]
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([process]))

    scan = stale_lock.scan_git_processes(stale_lock.Target(tmp_path), probe_cwd=tmp_path)

    assert scan == stale_lock.ProcessScan((), indeterminate)
