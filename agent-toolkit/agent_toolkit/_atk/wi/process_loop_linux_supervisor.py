import contextlib
import ctypes
import os
import pathlib
import select
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from typing import BinaryIO, Self

_PR_SET_CHILD_SUBREAPER = 36
_START_TIMEOUT = 10.0
_STOP_TIMEOUT = 5.0
_TERM_GRACE = 0.25


class SupervisorLost(RuntimeError):
    pass


class LinuxSupervisor:
    def __init__(self, channel: socket.socket, pid: int) -> None:
        self._channel = channel
        self.pid = pid
        self._returncode: int | None = None
        self._closed = False

    @classmethod
    @contextlib.contextmanager
    def launch(
        cls, argv: list[str], *, env: dict[str, str], cwd: pathlib.Path, stdout: BinaryIO | None
    ) -> Generator[Self | None]:
        if sys.platform != "linux":
            yield None
            return
        parent, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with parent:
            with child:
                supervisor = subprocess.Popen(
                    [sys.executable, str(pathlib.Path(__file__).resolve()), str(child.fileno()), *argv],
                    env=env,
                    cwd=cwd,
                    stdout=stdout,
                    pass_fds=(child.fileno(),),
                )
            try:
                try:
                    parent.settimeout(_START_TIMEOUT)
                    ready = parent.recv(4096)
                except OSError as error:
                    raise SupervisorLost(
                        f"監督PID {supervisor.pid}から巡回エンジンの起動応答を受け取れない: {error}"
                    ) from error
                if ready == b"unsupported":
                    yield None
                elif ready.startswith(b"started ") and ready.removeprefix(b"started ").isdigit():
                    pid = int(ready.removeprefix(b"started "))
                    yield cls(parent, pid)
                elif ready.startswith(b"launch "):
                    raise OSError(ready.removeprefix(b"launch ").decode(errors="replace"))
                else:
                    raise SupervisorLost(f"監督PID {supervisor.pid}から巡回エンジンの起動を確認できない")
            finally:
                parent.close()
                try:
                    supervisor.wait(timeout=_STOP_TIMEOUT + 1)
                except subprocess.TimeoutExpired as error:
                    raise SupervisorLost(f"巡回エンジン監督PID {supervisor.pid}の終了を確認できない") from error

    def acknowledge_identity(self) -> None:
        self._send(b"identified")

    def _send(self, message: bytes) -> None:
        try:
            self._channel.sendall(message)
        except OSError as error:
            raise SupervisorLost("巡回エンジン監督へ要求を渡せない") from error

    def _receive(self, timeout: float) -> bytes:
        try:
            self._channel.settimeout(timeout if timeout > 0 else 0)
            packet = self._channel.recv(4096)
        except BlockingIOError, TimeoutError:
            raise subprocess.TimeoutExpired("process-loop", timeout) from None
        except OSError as error:
            raise SupervisorLost("巡回エンジン監督から応答を受け取れない") from error
        if not packet or packet.startswith(b"failed "):
            raise SupervisorLost(packet.removeprefix(b"failed ").decode(errors="replace") or "巡回エンジン監督が失われた")
        return packet

    def poll(self) -> int | None:
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def wait(self, timeout: float) -> int:
        if self._returncode is None:
            packet = self._receive(timeout)
            if not self._record_stopped(packet) and not packet.startswith(b"exit "):
                raise SupervisorLost("巡回エンジンの終了応答が不正")
            if self._returncode is None:
                self._returncode = int(packet.removeprefix(b"exit "))
        return self._returncode

    def finish(self) -> None:
        self._confirm(b"release")

    def stop(self) -> None:
        self._confirm(b"stop")

    def _record_stopped(self, packet: bytes) -> bool:
        if not packet.startswith(b"stopped "):
            return False
        self._returncode = int(packet.removeprefix(b"stopped "))
        self._closed = True
        return True

    def _confirm(self, command: bytes) -> None:
        if self._closed:
            return
        self._channel.settimeout(_STOP_TIMEOUT)
        # TTYのシグナルで監督が先に回収した場合は、送信が失敗しても応答を受け取れる。  # pyfltr: allow-comment
        with contextlib.suppress(SupervisorLost):
            self._send(command)
        deadline = time.monotonic() + _STOP_TIMEOUT
        try:
            packet = self._receive(_STOP_TIMEOUT)
            if packet.startswith(b"exit "):
                self._returncode = int(packet.removeprefix(b"exit "))
                packet = self._receive(deadline - time.monotonic())
        except subprocess.TimeoutExpired as error:
            raise SupervisorLost("巡回エンジンの終了処理が時間内に完了しない") from error
        if self._record_stopped(packet):
            return
        if command != b"release" or packet != command:
            raise SupervisorLost("巡回エンジンの終了処理の応答が一致しない")
        self._closed = True


def _reap(engine: subprocess.Popen[bytes], sent: dict[int, signal.Signals] | None = None) -> bool:
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if not pid:
            return False
        if sent is not None:
            sent.pop(pid, None)
        if pid == engine.pid and engine.returncode is None:
            engine.returncode = os.waitstatus_to_exitcode(status)


def _reclaim(engine: subprocess.Popen[bytes]) -> None:
    children = pathlib.Path(f"/proc/self/task/{os.getpid()}/children")
    initial = time.monotonic()
    sent: dict[int, signal.Signals] = {}
    # /procの空一覧は回収の証拠にせず、waitpidのECHILDまで続ける。  # pyfltr: allow-comment
    while not _reap(engine, sent):
        elapsed = time.monotonic() - initial
        if elapsed >= _STOP_TIMEOUT - 1:
            raise SupervisorLost("巡回エンジンの子孫の回収が時間内に完了しない")
        signum = signal.SIGTERM if elapsed < _TERM_GRACE else signal.SIGKILL
        for value in children.read_text(encoding="ascii").split():
            pid = int(value)
            if sent.get(pid) == signum:
                continue
            # 単一の回収主体で、子のPIDを再利用可能にするwaitpidを挟まずにpidfdを開く。  # pyfltr: allow-comment
            with contextlib.suppress(ProcessLookupError):
                fd = os.pidfd_open(pid)
                try:
                    signal.pidfd_send_signal(fd, signum)
                    sent[pid] = signum
                finally:
                    os.close(fd)
        time.sleep(0.01)


def _supervise(channel: socket.socket, argv: list[str]) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if (
        not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"))
        or libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0
    ):
        channel.sendall(b"unsupported")
        return
    try:
        os.close(os.pidfd_open(os.getpid()))
        pathlib.Path(f"/proc/self/task/{os.getpid()}/children").stat()
    except OSError:
        channel.sendall(b"unsupported")
        return
    wake_r, wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    signal.set_wakeup_fd(wake_w)
    stopping = False

    def request_stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    for signum in (signal.SIGCHLD, signal.SIGINT):
        signal.signal(signum, lambda *_: None)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, request_stop)
    try:
        engine = subprocess.Popen(argv)
    except OSError as error:
        channel.sendall(f"launch {error}".encode()[:4096])
        return
    try:
        channel.sendall(f"started {engine.pid}".encode())
        identified = False
        control_fd = channel.fileno()
        while not stopping:
            readable, _, _ = select.select([wake_r, control_fd], [], [])
            if wake_r in readable:
                os.read(wake_r, 4096)
            if stopping:
                break
            if control_fd in readable:
                request = channel.recv(64)
                if request == b"release" and engine.returncode is not None:
                    _reap(engine)
                    channel.sendall(b"release")
                    return
                if request != b"identified" or identified:
                    break
                identified = True
            if identified:
                previous = engine.returncode
                _reap(engine)
                if previous is None and engine.returncode is not None:
                    channel.sendall(f"exit {engine.returncode}".encode())
    except BrokenPipeError, ConnectionResetError:
        pass
    _reclaim(engine)
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        channel.sendall(f"stopped {engine.returncode}".encode())


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as control:
        try:
            _supervise(control, sys.argv[2:])
        except (OSError, SupervisorLost) as exc:
            with contextlib.suppress(OSError):
                control.sendall(f"failed {exc}".encode()[:4096])
            raise
