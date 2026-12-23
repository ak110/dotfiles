from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import socket
import struct
from collections.abc import Generator, Mapping
from multiprocessing import connection
from typing import Any

from agent_toolkit._common import runtime_environment, service_alive, service_distribution

# 同期転送側は軽量に保ち、asyncio・worker・Win32は使う分岐だけで読み込む。
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server.session_errors import ProcessIdentityMismatch


def namespace(caller: runtime_environment.CallerContext) -> pathlib.Path:
    return service_distribution.scoped_namespace(
        service_distribution.normal_namespace(caller), caller.environment.get(service_distribution.SCOPE_ENV)
    )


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


def authenticate(peer: connection.Connection, expected_process: str) -> None:
    if os.name == "nt":
        from agent_toolkit._agents_server import windows_service_transport

        windows_service_transport.authenticate(peer, expected_process)
        return
    with socket.socket(fileno=os.dup(peer.fileno())) as stream:
        pid, uid, _gid = struct.unpack("3i", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    if uid != os.geteuid():
        raise PermissionError(Check.OWNER.explain("管理サービスの接続先が同じOSアカウントではありません"))
    if process_identity(pid) != expected_process:
        raise ProcessIdentityMismatch("管理サービスの接続先プロセスが発見記録と一致しません")


@contextlib.contextmanager
def connect(address: str, expected_process: str) -> Generator[connection.Connection]:
    family = "AF_PIPE" if os.name == "nt" else "AF_UNIX"
    with contextlib.ExitStack() as stack:
        try:
            peer = stack.enter_context(connection.Client(address, family=family, authkey=None))
            authenticate(peer, expected_process)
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
