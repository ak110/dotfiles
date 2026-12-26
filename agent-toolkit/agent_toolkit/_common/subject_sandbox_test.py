from __future__ import annotations

import os
import pathlib
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Generator

import psutil
import pytest

from agent_toolkit._common import storage_locations, subject_sandbox, subject_write_guard

_REAL = [
    pytest.mark.linux_vm,
    pytest.mark.skipif(sys.platform != "linux" or os.getuid() == 0, reason="一般ユーザーのLinuxの名前空間が要る"),
]


class _Subject:
    def __init__(self, work: pathlib.Path, sandbox: subject_sandbox.Sandbox) -> None:
        self.work = work
        self.sandbox = sandbox

    def run(self, command: str) -> subprocess.CompletedProcess[str]:
        wrapped = self.sandbox.wrap(command, str(self.work))
        environment = {**os.environ, "LC_ALL": "C"}
        return subprocess.run(
            ["bash", "-c", wrapped], cwd=self.work, env=environment, capture_output=True, text=True, check=False
        )


@pytest.fixture(name="work")
def _work(tmp_path: pathlib.Path) -> pathlib.Path:
    work = tmp_path / "作業 領域"
    work.mkdir()
    return work


@pytest.fixture(name="subject")
def _subject(work: pathlib.Path) -> Generator[_Subject]:
    with subject_sandbox.open_sandbox(work, os.environ) as sandbox:
        assert sandbox.pid is not None, sandbox.unavailable
        yield _Subject(work, sandbox)


_TEST_MODULE = """import unittest
class T(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(1 + 1, 2)
"""


@pytest.mark.usefixtures("own_process_tree")
class TestRealNamespace:
    pytestmark = _REAL

    def test_ordinary_work_runs_inside_the_workspace(self, subject: _Subject) -> None:
        (subject.work / "test_sample.py").write_text(_TEST_MODULE, encoding="utf-8")
        for command in (
            "python3 -m unittest",
            'awk \'BEGIN { print "made" > "made.txt" }\'',
            'file=$(mktemp) && echo x > "$file" && test -s "$file"',
            "git init -q . && git add -A && git -c user.name=t -c user.email=t@example.invalid commit -q -m init",
        ):
            result = subject.run(command)
            assert result.returncode == 0, (command, result.stderr)
        assert (subject.work / "made.txt").read_text(encoding="utf-8") == "made\n"
        assert list((subject.work / ".git/refs/heads").iterdir())

    @pytest.mark.parametrize(
        "command",
        [
            "echo x > {outside}",
            "truncate -s 0 {outside}",
            "rm -f {outside}",
            "mv {outside} moved.txt",
            "touch {parent}/created.txt",
            "python3 -c 'import os; os.truncate(\"{outside}\", 0)'",
            "python3 -c 'import os; os.unlink(\"{outside}\")'",
            'python3 -c \'open("{parent}/created.txt", "w")\'',
        ],
    )
    def test_files_outside_the_workspace_stay_unchanged(self, subject: _Subject, command: str) -> None:
        parent = subject.work.parent
        outside = parent / "outside.txt"
        outside.write_text("keep", encoding="utf-8")

        result = subject.run(command.format(outside=outside, parent=parent))

        assert result.returncode != 0
        assert "Read-only file system" in result.stderr
        assert outside.read_text(encoding="utf-8") == "keep"
        assert not (parent / "created.txt").exists()

    @pytest.mark.filterwarnings("error::DeprecationWarning")
    def test_only_the_temporary_area_of_the_own_session_is_writable(
        self, subject: _Subject, request: pytest.FixtureRequest
    ) -> None:
        root = storage_locations.managed_temp_dir()
        own, other = (root / storage_locations.session_temp_name(name) for name in ("own", "other"))
        for directory in (own, other):
            directory.mkdir(parents=True)

        def run(command: str) -> subprocess.CompletedProcess[str]:
            payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(subject.work), "session_id": "own"}
            decision = subject_write_guard.decide(payload, [subject.work], subject.sandbox)
            assert decision is not None
            output = decision["hookSpecificOutput"]
            assert output["permissionDecision"] == "allow"
            return subprocess.run(
                ["bash", "-c", output["updatedInput"]["command"]],
                env={**os.environ, "LC_ALL": "C"},
                capture_output=True,
                text=True,
                check=False,
            )

        release = threading.Event()
        threading.Thread(target=release.wait, daemon=True).start()
        request.addfinalizer(release.set)
        for text in ("first", "second"):
            result = run(f"echo {text} >> {own}/log")
            assert result.returncode == 0, result.stderr
        assert (own / "log").read_text(encoding="utf-8") == "first\nsecond\n"
        for path in (other / "log", root / "log", subject.work.parent / "log"):
            assert "Read-only file system" in run(f"echo x > {path}").stderr
            assert not path.exists()

    def test_real_queue_directory_is_read_only(self, subject: _Subject) -> None:
        queue = subject.work.parent / "private-notes"
        queue.mkdir()

        result = subject.run(f"touch {queue}/wi.md")

        assert "Read-only file system" in result.stderr
        assert not list(queue.iterdir())

    def test_mounts_cannot_be_made_writable_again(self, subject: _Subject) -> None:
        parent = subject.work.parent
        for prefix in ("", "unshare --user --map-root-user --mount "):
            assert subject.run(f"{prefix}mount -o remount,bind,rw / && touch {parent}/created.txt").returncode != 0
        assert not (parent / "created.txt").exists()

    def test_outside_processes_and_network_are_out_of_reach(self, subject: _Subject) -> None:
        with subprocess.Popen(["sleep", "60"]) as outside, socket.create_server(("127.0.0.1", 0)) as server:
            try:
                connect = "import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=2)"
                assert subject.run(f"kill {outside.pid}").returncode != 0
                assert subject.run("pkill sleep").returncode != 0
                assert outside.poll() is None
                for host, port in (("127.0.0.1", server.getsockname()[1]), ("140.82.112.3", 443)):
                    assert subject.run(f"python3 -c '{connect}' {host} {port}").returncode != 0
                assert subject.run("ls -A /run").stdout == ""
            finally:
                outside.kill()

    def test_listening_sockets_outside_refuse_connections(self, tmp_path_factory: pytest.TempPathFactory) -> None:
        root = tmp_path_factory.mktemp("s")
        work = root / "w"
        work.mkdir()
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(root / "x"))
            server.listen()
            code = "import socket, sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1])"
            assert subprocess.run([sys.executable, "-c", code, str(root / "x")], check=False).returncode == 0
            with subject_sandbox.open_sandbox(work, os.environ) as sandbox:
                result = _Subject(work, sandbox).run(f"python3 -c '{code}' {root}/x")
        assert "ConnectionRefusedError" in result.stderr

    def test_server_is_reachable_from_later_calls_and_ends_with_the_trial(self, work: pathlib.Path) -> None:
        with subject_sandbox.open_sandbox(work, os.environ) as sandbox:
            subject = _Subject(work, sandbox)
            assert subject.run("python3 -m http.server 8000 --bind 127.0.0.1 > log 2>&1 &").returncode == 0
            code = 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8000/").status)'
            retry = f"for _ in $(seq 50); do python3 -c '{code}' 2>/dev/null && exit; sleep 0.1; done; exit 1"
            assert subject.run(retry).stdout == "200\n"
            assert sandbox.pid is not None
            inside = psutil.Process(sandbox.pid).children(recursive=True)
            assert any("http.server" in process.cmdline() for process in inside)
        assert not [process for process in inside if process.is_running()]

    @pytest.mark.skipif(shutil.which("uv") is None, reason="uvが要る")
    def test_uv_uses_a_private_copy_of_the_host_cache(self, work: pathlib.Path, tmp_path: pathlib.Path) -> None:
        cache = tmp_path / "uv-cache"
        cache.mkdir()
        (cache / "host.txt").write_text("host", encoding="utf-8")
        with subject_sandbox.open_sandbox(work, {**os.environ, "UV_CACHE_DIR": str(cache)}) as sandbox:
            result = _Subject(work, sandbox).run(
                f"cat {cache}/host.txt && uv run --no-project --cache-dir {cache} python -c 'print(1)' && rm {cache}/host.txt"
            )
        assert result.returncode == 0, result.stderr
        assert result.stdout == "host1\n"
        assert [path.name for path in cache.iterdir()] == ["host.txt"]


@pytest.mark.parametrize(("line", "raised"), [('{"error": "残る"}', True), ("", True), ('{"unavailable": "断られた"}', False)])
def test_trial_starts_only_with_a_confirmed_or_denied_shell(
    work: pathlib.Path, monkeypatch: pytest.MonkeyPatch, line: str, raised: bool
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        subject_sandbox, "module_command", lambda *_: [sys.executable, "-c", f"print({line!r})" if line else ""]
    )

    if raised:
        with pytest.raises(subject_sandbox.SandboxError), subject_sandbox.open_sandbox(work, os.environ):
            pass
        return
    with subject_sandbox.open_sandbox(work, os.environ) as sandbox:
        assert sandbox == subject_sandbox.Sandbox(unavailable="断られた")


def test_host_without_namespaces_reports_the_reason(work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with subject_sandbox.open_sandbox(work, os.environ) as sandbox:
        assert sandbox.pid is None and sandbox.unavailable
