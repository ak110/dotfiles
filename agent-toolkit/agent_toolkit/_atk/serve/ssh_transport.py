import contextlib
import os
import pathlib
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field

import quart

from agent_toolkit._common import private_directory
from agent_toolkit._common.process_tree import stop_process_tree

_APP_KEY = "atk_remote_ssh_transport"
_CONNECT_TIMEOUT = 5.0
_LEADER_FLAGS = (
    "-MN",
    "-o",
    "BatchMode=yes",
    "-o",
    "ControlPersist=no",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=10",
    "-o",
    "ServerAliveCountMax=3",
    "-o",
    "ClearAllForwardings=yes",
)


def _runtime_directory() -> pathlib.Path | None:
    if os.name != "posix":
        return None
    for candidate in (os.environ.get("XDG_RUNTIME_DIR"), f"/run/user/{os.getuid()}"):
        if not candidate:
            continue
        path = pathlib.Path(candidate)
        try:
            info = path.stat()
        except OSError:
            continue
        if (
            path.is_absolute()
            and len(os.fsencode(path)) <= 60
            and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077
        ):
            return path
    return None


def install(app: quart.Quart) -> None:
    if (runtime := _runtime_directory()) is not None:
        app.extensions[_APP_KEY] = _Transport(runtime)


def control_path(host: str, timeout: float) -> str | None:
    if not quart.has_app_context():
        return None
    transport = quart.current_app.extensions.get(_APP_KEY)
    if not isinstance(transport, _Transport):
        return None
    return transport.path(host, timeout)


def close(app: quart.Quart) -> None:
    if isinstance(transport := app.extensions.get(_APP_KEY), _Transport):
        transport.close()


def client_options(socket: str | None) -> tuple[str, ...]:
    if socket is None:
        return ()
    # pyfltr: allow-comment 接続口の消失後に同じ要求を別のSSH接続で実行しない。新規要求だけが再接続できる。
    return ("-S", socket.replace("%", "%%"), "-o", "ControlMaster=no", "-o", "ProxyCommand=false")


@dataclass
class _Peer:
    lock: threading.Lock = field(default_factory=threading.Lock)
    connection: tuple[pathlib.Path, subprocess.Popen[bytes]] | None = None


class _Transport:
    def __init__(self, runtime: pathlib.Path) -> None:
        self._runtime = runtime
        self._resources = contextlib.ExitStack()
        self._directory: pathlib.Path | None = None
        self._peers: dict[str, _Peer] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._next_socket = 0

    def path(self, host: str, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        command = ["ssh", *_LEADER_FLAGS, "--", host]
        with self._lock:
            if self._closed:
                raise OSError("リモート接続の受付を終了しました")
            peer = self._peers.get(host)
            if peer is None:
                peer = self._peers[host] = _Peer()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not peer.lock.acquire(timeout=remaining):
            raise subprocess.TimeoutExpired(command, timeout)
        try:
            with self._lock:
                if self._closed:
                    raise OSError("リモート接続の受付を終了しました")
            previous = peer.connection
            if previous is not None and previous[1].poll() is None:
                if previous[0].is_socket():
                    return str(previous[0])
                stop_process_tree(previous[1])
            if deadline <= time.monotonic():
                raise subprocess.TimeoutExpired(command, timeout)
            if previous is not None:
                previous[0].unlink(missing_ok=True)
            path = self._allocate()
            directory = path.parent
            with tempfile.TemporaryFile(dir=directory) as errors:
                process = subprocess.Popen(
                    ["ssh", *_LEADER_FLAGS, "-S", str(path).replace("%", "%%"), "--", host],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=errors,
                    start_new_session=True,
                )
                try:
                    _wait_for_socket(path, process, command, min(deadline, time.monotonic() + _CONNECT_TIMEOUT))
                except subprocess.CalledProcessError as error:
                    errors.seek(0)
                    error.stderr = errors.read(4096)
                    stop_process_tree(process)
                    path.unlink(missing_ok=True)
                    raise
                except BaseException:
                    stop_process_tree(process)
                    path.unlink(missing_ok=True)
                    raise
            peer.connection = (path, process)
            return str(path)
        finally:
            peer.lock.release()

    def _allocate(self) -> pathlib.Path:
        with self._lock:
            if self._closed:
                raise OSError("リモート接続の受付を終了しました")
            if self._directory is None:
                self._directory = self._resources.enter_context(private_directory.temporary(self._runtime, "atk-ssh-"))
            path = self._directory / str(self._next_socket)
            self._next_socket += 1
            return path

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            peers = tuple(self._peers.values())
            self._peers.clear()
        for peer in peers:
            with peer.lock:
                if peer.connection is not None and peer.connection[1].poll() is None:
                    stop_process_tree(peer.connection[1])
        self._resources.close()
        self._directory = None


def _wait_for_socket(path: pathlib.Path, process: subprocess.Popen[bytes], command: list[str], deadline: float) -> None:
    while not path.is_socket():
        returncode = process.poll()
        if returncode is not None:
            raise subprocess.CalledProcessError(returncode or 255, command)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, _CONNECT_TIMEOUT)
        time.sleep(min(0.025, remaining))
