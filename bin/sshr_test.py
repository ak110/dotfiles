import contextlib
import io
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

import psutil
import pytest

from libexec import sshr_background

_BIN = pathlib.Path(__file__).resolve().parent
_BACKGROUND = [sys.executable, str(_BIN.parent / "libexec/sshr_background.py")]
_LAUNCHER = [str(_BIN / ("sshr.cmd" if sys.platform == "win32" else "sshr"))]
_FAKE_SSH = """
import json, pathlib, signal, sys, time
root = pathlib.Path(__file__).parent
arguments = sys.argv[1:]
if "-G" in arguments:
    print("forkafterauthentication yes")
    print("sessiontype none")
    if any("R" in argument for argument in arguments):
        print("remoteforward 1 [localhost]:2")
    sys.exit()
number = len(list(root.glob("call-*")))
temporary = root / "writing"
temporary.write_text(json.dumps(arguments), encoding="utf-8")
temporary.replace(root / f"call-{number}")
def wait(name):
    while not (root / name).exists():
        time.sleep(0.02)
if (root / "exit").exists():
    print("ssh: failed", file=sys.stderr)
    sys.exit(int((root / "exit").read_text()))
if "LogLevel=DEBUG1" in arguments:
    if any("R" in argument for argument in arguments):
        print("debug1: Entering interactive session.", file=sys.stderr, flush=True)
    if sys.platform != "win32":
        assert signal.getsignal(signal.SIGTSTP) == signal.SIG_IGN
    print("waiting for forwarding", file=sys.stderr, flush=True)
    wait("open")
    if any("R" in argument for argument in arguments):
        print("debug1: forwarding_success: all expected forwarding replies received", file=sys.stderr, flush=True)
    else:
        print("debug1: Entering interactive session.", file=sys.stderr, flush=True)
wait(f"cut-{number}")
sys.exit(int((root / f"cut-{number}").read_text() or 255))
"""


def _wait(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 60
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.fixture(name="stub")
def _stub(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = tmp_path / "stub"
    root.mkdir()
    (root / "fake.py").write_text(_FAKE_SSH, encoding="utf-8")
    if sys.platform == "win32":
        (root / "ssh.cmd").write_text(f'@"{sys.executable}" "{root / "fake.py"}" %*\n', encoding="cp932")
    else:
        (root / "ssh").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{root / "fake.py"}" "$@"\n', encoding="utf-8")
        (root / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{root}{os.pathsep}{os.environ['PATH']}")
    return root


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=60)


def _calls(root: pathlib.Path) -> list[list[str]]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(root.glob("call-*"))]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["-fNL", "1:f:2", "host"], ["-NL", "1:f:2", "host"]),
        (["-f", "-N", "-L", "1:f:2", "host"], ["-N", "-L", "1:f:2", "host"]),
        (["-i", "-f", "-lfoo", "host", "-Nf"], ["-i", "-f", "-lfoo", "host", "-N"]),
        (["-qf", "host", "tail", "-f", "a b"], ["host", "tail", "-f", "a b"]),
        (["-f", "--", "host", "-f"], ["--", "host", "-f"]),
    ],
)
def test_background_removes_only_own_option_and_returns_first_failure(
    stub: pathlib.Path, arguments: list[str], expected: list[str]
) -> None:
    (stub / "exit").write_text("254", encoding="utf-8")
    result = _run([*_BACKGROUND, *arguments])
    assert result.returncode == 254
    assert "ssh: failed" in result.stderr
    calls = _calls(stub)
    assert len(calls) == 1
    assert calls[0][-len(expected) :] == expected
    assert not any(argument.startswith("-") and "f" in argument for argument in calls[0][: -len(expected)])


@pytest.mark.parametrize("failure", ["spawn", "relay", "stop_command"])
def test_aborted_start_reaps_supervisor(stub: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    popen = subprocess.Popen
    started: list[subprocess.Popen[Any]] = []

    def launch(command: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        process = popen(command, **kwargs)
        if "--supervise" in command:
            started.append(process)
            if failure == "spawn":
                signal.raise_signal(signal.SIGINT)
        return process

    class Output(io.TextIOWrapper):
        def write(self, text: str, /) -> int:
            if failure == "stop_command" and "kill" in text:
                raise KeyboardInterrupt
            return super().write(text)

    monkeypatch.setattr(subprocess, "Popen", launch)
    if failure != "relay":
        (stub / "open").touch()
    read, write = os.pipe()
    if failure == "relay":
        os.close(read)
    try:
        with Output(os.fdopen(write, "wb", buffering=0), encoding="utf-8") as output:
            monkeypatch.setattr(sys, "stderr", output)
            with pytest.raises(BrokenPipeError if failure == "relay" else KeyboardInterrupt):
                sshr_background._start(["-fN", "host"])
            assert len(started) == 1
            assert started[0].poll() is not None
    finally:
        if failure != "relay":
            os.close(read)
        for process in started:
            if process.poll() is None:
                if sys.platform == "win32":
                    _run(["taskkill", "/PID", str(process.pid), "/T", "/F"])
                else:
                    process.terminate()
                process.wait(5)
            if process.stderr is not None:
                process.stderr.close()


@pytest.mark.parametrize("forward", ["-L", "-R"])
def test_background_returns_after_opening_then_reconnects_until_stopped(stub: pathlib.Path, forward: str) -> None:
    with subprocess.Popen(
        [*_BACKGROUND, "-fN", forward, "1:localhost:2", "host"], stderr=subprocess.PIPE, text=True, encoding="utf-8"
    ) as process:
        assert process.stderr is not None
        ready = process.stderr.readline()
        (stub / "open").touch()
        output = process.stderr.read()
        assert process.wait(60) == 0, output
    stop = re.search(r"taskkill /PID \d+ /T /F|kill \d+", output)
    assert stop is not None, output
    try:
        assert ready.strip() == "waiting for forwarding"
        # Windowsの`ssh`は、端末のウィンドウを閉じて接続を失った時も0で終わる。 pyfltr: allow-comment(外部制約)
        (stub / "cut-0.tmp").write_text("0" if sys.platform == "win32" else "255", encoding="utf-8")
        (stub / "cut-0.tmp").replace(stub / "cut-0")
        _wait(lambda: len(_calls(stub)) == 2)
        assert "BatchMode=yes" in _calls(stub)[1]
    finally:
        command = stop.group().split() if sys.platform == "win32" else ["bash", "-c", stop.group()]
        assert _run(command).returncode == 0
    pid = re.search(r"\d+", stop.group())
    assert pid is not None
    if sys.platform != "win32":
        with contextlib.suppress(psutil.NoSuchProcess):
            supervisor = psutil.Process(int(pid.group()))
            _wait(lambda: supervisor.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD))
    (stub / "cut-1").touch()
    assert len(_calls(stub)) == 2


@pytest.mark.parametrize("arguments", [["host", "tail", "-f", "log"], ["-i", "-f", "host"], ["-lfoo", "host"]])
def test_without_option_is_left_to_the_foreground(stub: pathlib.Path, arguments: list[str]) -> None:
    assert _run([*_BACKGROUND, *arguments]).returncode == 200
    assert not _calls(stub)


def test_launcher_passes_arguments_and_repeats_until_success(stub: pathlib.Path) -> None:
    (stub / "exit").write_text("0", encoding="utf-8")
    assert _run([*_LAUNCHER, "-N", "-L", "1:a:2", "host", "a b"]).returncode == 0
    assert _calls(stub) == [["-N", "-L", "1:a:2", "host", "a b"]]


@pytest.mark.skipif(sys.platform == "win32", reason="uv.exeの代役をスクリプトで作れない")
def test_launcher_hands_only_background_option_to_supervisor(
    stub: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uv = tmp_path / "home/.local/bin/uv"
    uv.parent.mkdir(parents=True)
    uv.write_text(
        f'#!/bin/sh\nwhile [ "$1" != --script ]; do shift; done\nshift\nexec "{sys.executable}" "$@"\n', encoding="utf-8"
    )
    uv.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (stub / "exit").write_text("0", encoding="utf-8")
    assert _run([*_LAUNCHER, "host", "tail", "-f", "a b"]).returncode == 0
    assert _calls(stub) == [["host", "tail", "-f", "a b"]]
    (stub / "exit").write_text("254", encoding="utf-8")
    assert _run([*_LAUNCHER, "-fNL", "1:a:2", "host"]).returncode == 254
    assert _calls(stub)[1][-3:] == ["-NL", "1:a:2", "host"]
