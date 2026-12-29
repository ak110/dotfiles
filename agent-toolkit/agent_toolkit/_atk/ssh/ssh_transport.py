import asyncio
import concurrent.futures
import contextlib
import os
import pathlib
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import quart

from agent_toolkit._atk.ssh import ssh_mux
from agent_toolkit._common import private_directory, storage_locations
from agent_toolkit._common.process_tree import (
    CommandTimeoutError,
    ProcessCancelled,
    cancellation_requested,
    run_with_timeout,
    stop_process_tree,
)

_APP_KEY = "atk_remote_ssh_transport"
_CONNECT_TIMEOUT = 5.0
_IDLE_TIMEOUT = 600.0
_CONTROL_PROBE = (
    "Include ~/.ssh/config\nHost *\nInclude /etc/ssh/ssh_config\nHost *\n"
    "    ControlMaster autoask\n    ControlPersist 599\n    ControlPath /unallocated-atk-ssh-probe/control\n"
)
_PROBE_OPTIONS = {"controlmaster autoask", "controlpersist 599", "controlpath /unallocated-atk-ssh-probe/control"}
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
    configured = os.environ.get("XDG_RUNTIME_DIR")
    if configured is None:
        if any(os.environ.get(name) for name in storage_locations.TEST_ENVS) and (
            os.environ.get(storage_locations.ALLOW_USER_STORAGE_ENV) != "1"
        ):
            return None
        candidate = f"/run/user/{os.getuid()}"
    else:
        candidate = configured
    if not candidate:
        return None
    path = pathlib.Path(candidate)
    try:
        info = path.stat()
    except OSError:
        return None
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
    """POSIXはOpenSSHの`ControlMaster`、`ControlMaster`を使えないWindowsは`ssh_mux`の多重化を使う。
    pyfltr: allow-comment(外部制約)
    """
    if (runtime := _runtime_directory()) is not None:
        app.extensions[_APP_KEY] = _Transport(runtime)
    elif os.name == "nt":
        app.extensions[_APP_KEY] = ssh_mux.MuxTransport(asyncio.get_running_loop(), idle_timeout=_IDLE_TIMEOUT)


def _active_transport() -> _Transport | ssh_mux.MuxTransport | None:
    if not quart.has_app_context():
        return None
    transport = quart.current_app.extensions.get(_APP_KEY)
    return transport if isinstance(transport, (_Transport, ssh_mux.MuxTransport)) else None


def control_path(host: str, timeout: float) -> str | None:
    transport = _active_transport()
    return None if transport is None else transport.path(host, timeout)


def enabled() -> bool:
    return _active_transport() is not None


def track_resident(socket: str | None, process: asyncio.subprocess.Process) -> None:
    if socket is not None and isinstance(transport := _active_transport(), _Transport):
        transport.track_resident(socket, process.wait)


def close(app: quart.Quart) -> None:
    if isinstance(transport := app.extensions.get(_APP_KEY), (_Transport, ssh_mux.MuxTransport)):
        transport.close()


def client_options(socket: str | None) -> tuple[str, ...]:
    if socket is None:
        return ()
    return ("-S", socket.replace("%", "%%"), "-o", "ControlMaster=no", "-o", "ProxyCommand=false")


@dataclass
class _Peer:
    lock: threading.Lock = field(default_factory=threading.Lock)
    connection: tuple[pathlib.Path, subprocess.Popen[bytes]] | None = None
    timer: threading.Timer | None = None
    opt_out_until: float = 0.0


@dataclass
class _Lease:
    last_use: float
    residents: set[asyncio.Future[int]] = field(default_factory=set)


class _Transport:
    def __init__(self, runtime: pathlib.Path) -> None:
        self._runtime = runtime
        self._resources = contextlib.ExitStack()
        self._directory: pathlib.Path | None = None
        self._peers: dict[str, _Peer] = {}
        self._leases: dict[str, _Lease] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._next_socket = 0

    def path(self, host: str, timeout: float) -> str | None:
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
            raise CommandTimeoutError(command, timeout)
        try:
            with self._lock:
                if self._closed:
                    raise OSError("リモート接続の受付を終了しました")
            if time.monotonic() < peer.opt_out_until:
                return None
            previous = peer.connection
            if previous is not None and previous[1].poll() is None and previous[0].is_socket():
                self._note_use(peer, previous[0])
                return str(previous[0])
            self._stop(peer)
            if deadline <= time.monotonic():
                raise CommandTimeoutError(command, timeout)
            path = self._allocate()
            directory = path.parent
            if not _can_own_control(host, directory / "ssh-config-probe", deadline - time.monotonic()):
                peer.opt_out_until = time.monotonic() + _IDLE_TIMEOUT
                return None
            if deadline <= time.monotonic():
                raise CommandTimeoutError(command, timeout)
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
            self._note_use(peer, path)
            return str(path)
        finally:
            peer.lock.release()

    def _allocate(self) -> pathlib.Path:
        with self._lock:
            if self._closed:
                raise OSError("リモート接続の受付を終了しました")
            if self._directory is None:
                self._directory = self._resources.enter_context(private_directory.temporary(self._runtime, "atk-ssh-"))
                (self._directory / "ssh-config-probe").write_text(_CONTROL_PROBE, encoding="utf-8")
            path = self._directory / str(self._next_socket)
            self._next_socket += 1
            return path

    def _note_use(self, peer: _Peer, path: pathlib.Path) -> None:
        with self._lock:
            now = time.monotonic()
            self._leases.setdefault(str(path), _Lease(now)).last_use = now
        if peer.timer is None:
            self._schedule(peer, _IDLE_TIMEOUT)

    def _schedule(self, peer: _Peer, delay: float) -> None:
        peer.timer = threading.Timer(delay, self._expire, (peer,))
        peer.timer.daemon = True
        peer.timer.start()

    def _expire(self, peer: _Peer) -> None:
        with peer.lock:
            if threading.current_thread() is not peer.timer or peer.connection is None:
                return
            peer.timer = None
            with self._lock:
                lease = self._leases[str(peer.connection[0])]
                remaining = _IDLE_TIMEOUT if lease.residents else lease.last_use + _IDLE_TIMEOUT - time.monotonic()
            if remaining > 0:
                self._schedule(peer, remaining)
            else:
                self._stop(peer)

    def track_resident(self, socket: str, wait_for_exit: Callable[[], Awaitable[int]]) -> None:
        with self._lock:
            lease = self._leases.get(socket)
            if lease is None:
                return
            waiter = asyncio.ensure_future(wait_for_exit())
            lease.residents.add(waiter)

        def released(task: asyncio.Future[int]) -> None:
            with self._lock:
                lease.residents.discard(task)
                lease.last_use = time.monotonic()

        waiter.add_done_callback(released)

    def _stop(self, peer: _Peer) -> None:
        if peer.timer is not None:
            peer.timer.cancel()
            peer.timer = None
        if peer.connection is not None:
            path, process = peer.connection
            if process.poll() is None:
                stop_process_tree(process)
            path.unlink(missing_ok=True)
            with self._lock:
                self._leases.pop(str(path), None)
            peer.connection = None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            peers = tuple(self._peers.values())
            self._peers.clear()

        def close_peer(peer: _Peer) -> None:
            with peer.lock:
                self._stop(peer)

        with concurrent.futures.ThreadPoolExecutor() as pool:
            list(pool.map(close_peer, peers))
        self._resources.close()
        self._directory = None


def _can_own_control(host: str, config: pathlib.Path, timeout: float) -> bool:
    if timeout <= 0:
        return False
    try:
        result = run_with_timeout(
            ["ssh", "-F", str(config), "-G", "--", host],
            capture_output=True,
            check=False,
            timeout=min(timeout, _CONNECT_TIMEOUT),
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and _PROBE_OPTIONS.issubset(result.stdout.splitlines())


def _wait_for_socket(path: pathlib.Path, process: subprocess.Popen[bytes], command: list[str], deadline: float) -> None:
    while not path.is_socket():
        if cancellation_requested():
            raise ProcessCancelled
        returncode = process.poll()
        if returncode is not None:
            raise subprocess.CalledProcessError(returncode or 255, command)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CommandTimeoutError(command, _CONNECT_TIMEOUT)
        time.sleep(min(0.025, remaining))
