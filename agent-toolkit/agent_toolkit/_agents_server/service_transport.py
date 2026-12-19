from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import select
import socket
import struct
import sys
import threading
from collections.abc import Callable, Generator, Mapping
from multiprocessing import connection
from typing import TYPE_CHECKING, Any

from agent_toolkit._common import delegated_session, runtime_environment, service_alive, service_distribution

# 同期転送側は軽量に保ち、asyncio・worker・Win32は使う分岐だけで読み込む。
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server.session_errors import ProcessIdentityMismatch

if TYPE_CHECKING:
    import asyncio

_DISCONNECT_LOCK = threading.Lock()


class AsyncPeer:
    def __init__(self, peer: connection.Connection, counter: Callable[..., Any] | None = None) -> None:
        from concurrent.futures import ThreadPoolExecutor

        self.peer = peer
        self._counter = counter
        # 読取が待機していても同じ接続への応答を送れるよう、双方向の枠を分ける。
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agents-server-peer")
        self._pending: set[asyncio.Future[Any]] = set()
        self._closing: asyncio.Task[None] | None = None

    async def __aenter__(self) -> AsyncPeer:
        return self

    async def __aexit__(self, *_error: object) -> None:
        await self.close()

    async def call(self, function: Callable[..., Any], *arguments: Any) -> Any:
        import asyncio

        if self._closing is not None:
            raise EOFError("管理サービスの接続は終了しています")
        loop = asyncio.get_running_loop()
        if self._counter is None:
            future = loop.run_in_executor(self._executor, function, self.peer, *arguments)
        else:
            future = loop.run_in_executor(self._executor, self._counter, function, self.peer, *arguments)
        self._pending.add(future)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            disconnect(self.peer)
            await asyncio.gather(future, return_exceptions=True)
            raise
        finally:
            self._pending.discard(future)

    async def close(self) -> None:
        import asyncio

        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        try:
            await asyncio.shield(self._closing)
        except asyncio.CancelledError:
            await asyncio.gather(self._closing, return_exceptions=True)
            raise

    async def _close(self) -> None:
        import asyncio

        try:
            disconnect(self.peer)
        finally:
            await asyncio.gather(*self._pending, return_exceptions=True)
            self._executor.shutdown(wait=True)


_ACCEPT_TIMEOUT_MS = 500


class _SocketListener:
    def __init__(self, stream: socket.socket) -> None:
        self._stream = stream
        self.owner_socket: socket.socket | None = None

    def accept(self) -> connection.Connection:
        stream, _address = self._stream.accept()
        return connection.Connection(stream.detach())

    def accept_with_origin(self) -> tuple[connection.Connection, bool]:
        owner = self.owner_socket
        if owner is None:
            return self.accept(), False
        primary = self._stream.fileno()
        poll = select.poll()
        poll.register(primary, select.POLLIN)
        poll.register(owner, select.POLLIN)
        ready = poll.poll(_ACCEPT_TIMEOUT_MS)
        if not ready:
            raise TimeoutError
        if any(descriptor == primary for descriptor, _events in ready):
            return self.accept(), False
        stream, _address = owner.accept()
        return connection.Connection(stream.detach()), True

    def close(self) -> None:
        self._stream.close()
        if self.owner_socket is not None:
            self.owner_socket.close()


AUTO_PUBLISH_ENV = "AGENT_TOOLKIT_SERVICE_AUTO_PUBLISH"


def namespace(caller: runtime_environment.CallerContext) -> pathlib.Path:
    base = service_distribution.normal_namespace(caller)
    scope = caller.environment.get(service_distribution.SCOPE_ENV)
    root = caller.environment.get(delegated_session.CALLER_PLUGIN_ROOT_ENV)
    if not scope and root and caller.environment.get(service_distribution.UPDATE_ENV) != "1":
        scope = service_distribution.isolated_scope(base, pathlib.Path(root))
    return service_distribution.scoped_namespace(base, scope)


def namespaces(caller: runtime_environment.CallerContext) -> tuple[pathlib.Path, ...]:
    """呼出元の管理領域を、呼出元が渡した判定、受け取った側の規則での判定の順に返す。  pyfltr: allow-comment"""
    pinned = namespace(caller)
    scope = caller.environment.get(service_distribution.SCOPE_ENV)
    if not scope or not scope.startswith(service_distribution.DISTRIBUTION_SCOPE_PREFIX):
        return (pinned,)
    # pyfltr: allow-comment 旧来の照合規則を使う呼出元は隔離と判定した値を渡すため、受け取った側の規則でも判定する。
    environment = dict(caller.environment)
    del environment[service_distribution.SCOPE_ENV]
    rejudged = namespace(dataclasses.replace(caller, environment=environment))
    return (pinned,) if rejudged == pinned else (pinned, rejudged)


def plugin_caller(caller: runtime_environment.CallerContext, root: pathlib.Path) -> runtime_environment.CallerContext:
    root = service_distribution.service_root(root)
    environment = {**caller.environment, delegated_session.CALLER_PLUGIN_ROOT_ENV: str(root)}
    if not environment.get(service_distribution.SCOPE_ENV) and environment.get(service_distribution.UPDATE_ENV) != "1":
        base_caller = dataclasses.replace(caller, environment={**environment, service_distribution.UPDATE_ENV: "1"})
        scope = service_distribution.isolated_scope(namespace(base_caller), root)
        if scope:
            environment[service_distribution.SCOPE_ENV] = scope
    return dataclasses.replace(caller, environment=environment)


def current_scope(caller: runtime_environment.CallerContext, root: pathlib.Path) -> str:
    """`root`のコードで動く呼出元がつながる管理領域を、`SCOPE_ENV`へ渡して同じ領域を選べる値で返す。  pyfltr: allow-comment"""
    return plugin_caller(caller, root).environment.get(service_distribution.SCOPE_ENV) or service_distribution.NORMAL_SCOPE


def endpoint(directory: pathlib.Path, generation: str) -> str:
    identity = json.dumps([str(directory.resolve()), generation], ensure_ascii=False).encode("utf-8")
    suffix = hashlib.sha256(identity).hexdigest()
    if os.name == "nt":
        return rf"\\.\pipe\agent-toolkit-{suffix}"
    return "\0agent-toolkit-" + suffix


def process_identity(pid: int) -> str:
    if os.name == "nt":
        from agent_toolkit._agents_server import windows_service_transport

        return windows_service_transport.process_identity(pid)

    record = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return f"{pid}:{record.rsplit(')', 1)[1].split()[19]}"


ACCEPTANCE_HELD_EXIT = 75


class AcceptanceHeld(RuntimeError):
    """同じ世代の受付口を応答する常駐が持つため、新しい起動が受付を任せて終わることを示す。  pyfltr: allow-comment"""

    def __init__(self, generation: str) -> None:
        super().__init__(f"同じ世代の受付口を応答する常駐が持っています: generation={generation}")
        self.generation = generation


def process_visible(identity: object) -> bool:
    """識別子のプロセスを、この名前空間のプロセス一覧で確かめられるかを返す。  pyfltr: allow-comment

    偽でも、別の名前空間で生きている場合がある。生存の判定には`process_alive`を使う。
    """
    try:
        pid = int(str(identity).split(":", 1)[0])
        try:
            return process_identity(pid) == identity
        except PermissionError:
            # 自身のアカウントの/procは常に読めるため、Linuxでの拒否は別アカウントのプロセスを示す。
            # Windowsでは同じアカウントでも、非昇格のプロセスは別ログオンの昇格プロセス（SSH経由で起動した世代など）を開けない。
            if os.name != "nt":
                return False
            from agent_toolkit._agents_server import windows_service_transport

            return windows_service_transport.listed_process_alive(str(identity))
    except FileNotFoundError, ProcessLookupError, ValueError:
        return False


def process_alive(identity: object) -> bool:
    """識別子のプロセスが生きているかを、名前空間の違う管理サービスの印も含めて返す。  pyfltr: allow-comment"""
    return process_visible(identity) or service_alive.held(identity)


def other_network_namespace(identity: str) -> bool:
    if sys.platform != "linux":
        return False
    pid = identity.split(":", 1)[0]
    try:
        return os.readlink(f"/proc/{pid}/ns/net") != os.readlink("/proc/self/ns/net")
    except OSError:
        return False


def authenticate(peer: connection.Connection, *, server: bool, expected_process: str | None = None) -> int:
    if os.name == "nt":
        from agent_toolkit._agents_server import windows_service_transport

        return windows_service_transport.authenticate(peer, server=server, expected_process=expected_process)
    with socket.socket(fileno=os.dup(peer.fileno())) as stream:
        pid, uid, _gid = struct.unpack("3i", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    if uid != os.geteuid():
        raise PermissionError(Check.OWNER.explain("管理サービスの接続先が同じOSアカウントではありません"))
    if expected_process is not None and process_identity(pid) != expected_process:
        raise ProcessIdentityMismatch("管理サービスの接続先プロセスが発見記録と一致しません")
    return pid


@contextlib.contextmanager
def listen(address: str) -> Generator[Any]:
    if os.name == "nt":
        from agent_toolkit._agents_server import windows_service_transport

        with windows_service_transport.listen(address) as listener:
            yield listener
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.bind(address)
        stream.listen()
        stream.settimeout(_ACCEPT_TIMEOUT_MS / 1000)
        yield _SocketListener(stream)


@contextlib.contextmanager
def owner_listener(listener: Any, path: pathlib.Path | None) -> Generator[pathlib.Path | None]:
    if path is None or not isinstance(listener, _SocketListener):
        yield None
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.bind(str(path))
        try:
            stream.listen()
            stream.settimeout(listener._stream.gettimeout())
            listener.owner_socket = stream
            yield path
        finally:
            listener.owner_socket = None
            path.unlink(missing_ok=True)


def accept_with_origin(listener: Any) -> tuple[connection.Connection, bool]:
    if isinstance(listener, _SocketListener):
        return listener.accept_with_origin()
    return listener.accept(), False


@contextlib.contextmanager
def connect(address: str, expected_process: str) -> Generator[connection.Connection]:
    family = "AF_PIPE" if os.name == "nt" else "AF_UNIX"
    with contextlib.ExitStack() as stack:
        try:
            peer = stack.enter_context(connection.Client(address, family=family, authkey=None))
            authenticate(peer, server=False, expected_process=expected_process)
        except ProcessIdentityMismatch as error:
            if process_alive(expected_process):
                raise
            raise FileNotFoundError("発見記録の管理サービス世代が終了しました") from error
        yield peer


def send(peer: connection.Connection, payload: Mapping[str, Any]) -> None:
    peer.send_bytes(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def receive(peer: connection.Connection) -> dict[str, Any]:
    """認証済み接続のJSON objectを受け取り、境界で外形を確かめる。"""
    payload = json.loads(peer.recv_bytes())
    if not isinstance(payload, dict):
        raise ValueError("管理サービスのメッセージはJSON objectで指定する")
    return payload


def disconnect(peer: connection.Connection) -> None:
    # Connection.closeのclosed判定とCloseHandleは別操作なので、複数threadのcloseを原子的にする。
    # 送信側の状態ロックとは分け、待機中の送信をshutdown/closeで解除できるようにする。
    with _DISCONNECT_LOCK:
        if peer.closed:
            return
        if os.name != "nt":
            with contextlib.suppress(OSError, ValueError), socket.socket(fileno=os.dup(peer.fileno())) as stream:
                stream.shutdown(socket.SHUT_RDWR)
        peer.close()
