"""Codexの管理daemonへ問い合わせ、turnを実行中の会話を調べる。

端末を閉じてもSSHの接続を失っても、daemonの上のturnは動き続ける（codex-cli 0.180.0）。
再起動は最大300秒しか待たずにturnを止めるため、接続がないことだけでは再起動してよいと言えない。
pyfltr: allow-comment(外部制約)
"""

import asyncio
import shutil
import sys
import typing

from wsproto.utilities import ProtocolError

from pytools._internal import codex_runtime, codex_transport

_TIMEOUT = 30.0
_SETTLED = frozenset({"idle", "notLoaded"})


class QueryError(RuntimeError):
    pass


def unsettled_threads() -> tuple[str, ...]:
    binary = codex_runtime.find_runtime_launcher(windows=sys.platform == "win32") or shutil.which("codex")
    if binary is None:
        raise QueryError("codexが見つからない")
    try:
        return asyncio.run(_query(str(binary)))
    except TimeoutError as error:
        raise QueryError(f"daemonの応答が{_TIMEOUT:.0f}秒以内に終わらない: {error}") from error
    except (OSError, EOFError, ValueError, ProtocolError) as error:
        raise QueryError(f"daemonへ問い合わせできない: {type(error).__name__}: {error}") from error


async def _query(binary: str) -> tuple[str, ...]:
    environment = codex_runtime.shared_daemon_environment()
    async with asyncio.timeout(_TIMEOUT), codex_transport.native_proxy(binary, environment, timeout=_TIMEOUT) as channel:
        await _request(channel, "initialize", {"clientInfo": {"name": "dotfiles-daemon-restart", "version": "1"}})
        await channel.send({"method": "initialized", "params": {}})
        return await _unsettled(channel)


async def _unsettled(channel: codex_transport.RpcChannel) -> tuple[str, ...]:
    threads: list[str] = []
    cursor = None
    while True:
        page = await _request(channel, "thread/loaded/list", {} if cursor is None else {"cursor": cursor})
        data = page.get("data")
        if not isinstance(data, list):
            raise QueryError(f"thread/loaded/listの応答を読めない: {page}")
        threads.extend(str(thread) for thread in data)
        cursor = page.get("nextCursor")
        if cursor is None:
            break
    found = []
    for thread in threads:
        response = await _request(channel, "thread/read", {"threadId": thread})
        body = response.get("thread")
        status = body.get("status") if isinstance(body, dict) else None
        state = status.get("type") if isinstance(status, dict) else None
        if state not in _SETTLED:
            found.append(f"{thread}（{state}）")
    return tuple(found)


async def _request(channel: codex_transport.RpcChannel, method: str, params: dict[str, object]) -> dict[str, typing.Any]:
    await channel.send({"id": method, "method": method, "params": params})
    while True:
        message = await channel.receive()
        if message.get("id") != method or "method" in message:
            continue
        result = message.get("result")
        if not isinstance(result, dict):
            raise QueryError(f"{method}が失敗した: {message.get('error')}")
        return result
