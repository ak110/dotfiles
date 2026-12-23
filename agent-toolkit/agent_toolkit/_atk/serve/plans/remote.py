"""SSH先の計画ファイルの取得、全文検索、常駐接続による変更通知の受信。

SSH先ではリモートヘルパー（`atk_serve_plans_remote_helper.py`）を起動し、その入出力のプロトコルで一覧・本文・検索を扱う。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import json
import pathlib
import random
import typing

from agent_toolkit._atk.serve import remote as _atk_serve_remote
from agent_toolkit._atk.serve import resident_client
from agent_toolkit._atk.serve.plans.local_scan import REMOTE_BOOTSTRAP
from agent_toolkit._atk.serve.plans.roots import (
    DEFAULT_REMOTE_SEARCH_LIMIT,
    REMOTE_BACKOFF_INITIAL_SEC,
    REMOTE_BACKOFF_JITTER_RANGE,
    REMOTE_BACKOFF_MAX_SEC,
    REMOTE_STREAM_LIMIT_BYTES,
    RPC_REQUEST_TIMEOUT_SEC,
    SSH_TIMEOUT_SEC,
    BroadcastState,
    LineSource,
    SshRunner,
    deliver_host_info,
    deliver_host_status,
    deliver_refresh,
    deliver_root_info,
    deliver_root_status,
    logger,
    make_file_entry,
)
from agent_toolkit._common import stream_lines
from agent_toolkit._plan import bundle_kinds as _bundle_kinds

# 単発SSHの失敗の表現と標準エラー出力の整形はセッション画面と共通の契約とする。
RemoteHelperError = _atk_serve_remote.RemoteHelperError
_stderr_excerpt = _atk_serve_remote.stderr_excerpt


async def default_ssh_runner(host: str, op: str, args: list[str]) -> str:
    """SSH経由でこの画面のリモートヘルパーを単発実行し、stdoutをUTF-8文字列で返す。"""
    return await _atk_serve_remote.run_remote_read(REMOTE_BOOTSTRAP, host, op, args, timeout=SSH_TIMEOUT_SEC)


def _check_read_error(payload: typing.Mapping[str, typing.Any]) -> None:
    match payload.get("error_type"):
        case "not_found":
            raise FileNotFoundError
        case "permission_denied":
            raise PermissionError
        case "timeout":
            raise TimeoutError


def _decode_read_payload(payload: typing.Mapping[str, typing.Any]) -> str:
    data_b64 = str(payload["data"])
    return base64.b64decode(data_b64).decode("utf-8", errors="replace")


async def fetch_remote_file(
    host: str,
    rel: str,
    ssh_runner: SshRunner,
    watcher: RemoteWatcher | None = None,
    *,
    source_id: str = "",
) -> str:
    rel_b64 = base64.b64encode(rel.encode("utf-8")).decode("ascii")
    request_args: dict[str, str] = {"path": rel_b64}
    if source_id:
        request_args["source_id"] = source_id
    if watcher is not None and watcher.is_connected():
        try:
            response = await watcher.request("read", request_args)
        except Exception as error:  # noqa: BLE001  # RPC失敗は警告に残してfallbackへ進む
            # RPC失敗（タイムアウト・接続切断・応答エラー等）は警告のうえfallbackする。
            logger.warning("リモートRPC失敗 host=%s path=%s: %s（fallbackへ）", host, rel, error)
        else:
            if response.get("ok"):
                return _decode_read_payload(response)
            _check_read_error(response)
            error_msg = response.get("error", "(no error message)")
            # `ok=False`は権限不足・パス不正など恒久的な失敗を含むため、fallbackで取得し直す。
            logger.warning("リモートRPCエラー host=%s path=%s: %s（fallbackへ）", host, rel, error_msg)
    args = [rel_b64]
    if source_id:
        source_b64 = base64.b64encode(source_id.encode("utf-8")).decode("ascii")
        args = [source_b64, rel_b64]
    raw = await ssh_runner(host, "read", args)
    payload = json.loads(raw)
    _check_read_error(payload)
    return _decode_read_payload(payload)


class RemoteSearchSuperseded(Exception):
    """後続の検索要求へ置き換えられ、実行されないまま打ち切られたことを示す。

    置き換えられた要求へ別の検索語の結果や空集合を返すと、
    呼び出し元は誤った一覧を検索結果として扱う。打ち切りを明示的な失敗として伝える。
    """


type RemoteSearchResult = set[str] | set[tuple[str, str]]
type RemoteSearchRunner = typing.Callable[[], typing.Awaitable[RemoteSearchResult]]


@dataclasses.dataclass
class _PendingSearch:
    """待機中の検索要求（実行本体と、結果を受け取るFuture）。"""

    run: RemoteSearchRunner
    future: asyncio.Future[RemoteSearchResult]


class RemoteSearchCoordinator:
    """SSHによる代替の検索をホスト単位で直列化し、全ホスト合計の同時実行数にも上限を設ける。

    検索はエンドユーザーの入力ごとに発行されるため、素朴に実行するとSSHとリモートPythonの組が
    入力継続中に積み上がる。ホストごとに実行中1件・待機中1件へ制限し、
    3件目以降の到着時は待機中の要求を最新の1件へ置き換える。
    置き換えられた要求へは`RemoteSearchSuperseded`を返し、別の検索語の結果を共有しない。
    """

    def __init__(self, limit: int = DEFAULT_REMOTE_SEARCH_LIMIT) -> None:
        self._semaphore = asyncio.Semaphore(limit)
        # host -> 待機中の要求。実行中の要求はワーカーが保持するためここには現れない。
        self._pending: dict[str, _PendingSearch] = {}

        self._workers: dict[str, asyncio.Task[None]] = {}

    async def submit(self, host: str, run: RemoteSearchRunner) -> RemoteSearchResult:
        loop = asyncio.get_running_loop()
        request = _PendingSearch(run=run, future=loop.create_future())
        if host in self._workers:
            superseded = self._pending.get(host)
            self._pending[host] = request
            if superseded is not None and not superseded.future.done():
                superseded.future.set_exception(RemoteSearchSuperseded(f"リモート検索が後続要求へ置き換えられた: host={host}"))
        else:
            # 最初の要求は待機列を経由せず実行枠へ渡す。待機列へ置くと、
            # ワーカーの起動前に到着した後続要求が最初の要求を置き換える。
            self._workers[host] = asyncio.create_task(self._run_host(host, request))

        return await asyncio.shield(request.future)

    async def _run_host(self, host: str, request: _PendingSearch) -> None:
        """1ホスト分の要求を順に実行する。待機列が尽きた時点でホスト状態を削除して終了する。"""
        while True:
            async with self._semaphore:
                try:
                    result = await request.run()
                except asyncio.CancelledError:
                    if not request.future.done():
                        request.future.cancel()
                    raise
                except Exception as error:  # noqa: BLE001  # 失敗を要求のfutureへ伝える
                    if not request.future.done():
                        request.future.set_exception(error)
                else:
                    if not request.future.done():
                        request.future.set_result(result)
            next_request = self._pending.pop(host, None)
            if next_request is None:
                self._workers.pop(host, None)
                return
            request = next_request


async def search_remote_files(
    host: str,
    query: str,
    ssh_runner: SshRunner,
    watcher: RemoteWatcher | None = None,
    coordinator: RemoteSearchCoordinator | None = None,
    *,
    source_id: str | None = None,
) -> RemoteSearchResult:
    query_b64 = base64.b64encode(query.encode("utf-8")).decode("ascii")
    rpc_args: dict[str, str] = {"query": query_b64}
    if source_id:
        rpc_args["source_id"] = source_id
    if watcher is not None and watcher.is_connected():
        try:
            response = await watcher.request("search", rpc_args)
        except Exception as error:  # noqa: BLE001  # RPC失敗は警告に残してfallbackへ進む
            logger.warning("リモート検索RPC失敗 host=%s: %s（fallbackへ）", host, error)
        else:
            if response.get("ok"):
                matches = response.get("matches")
                if isinstance(matches, list):
                    return {
                        (str(item["source_id"]), str(item["path"]))
                        for item in matches
                        if isinstance(item, dict) and "source_id" in item and "path" in item
                    }
                if isinstance(response.get("paths"), list):
                    paths = {str(path) for path in response["paths"]}
                    if source_id:
                        return {(source_id, path) for path in paths}
                    return paths
            _check_read_error(response)
            logger.warning("リモート検索RPCエラー host=%s: %s（fallbackへ）", host, response.get("error"))

    async def _run_ssh_search() -> RemoteSearchResult:
        args = [query_b64]
        if source_id:
            source_b64 = base64.b64encode(source_id.encode("utf-8")).decode("ascii")
            args = [source_b64, query_b64]
        raw = await ssh_runner(host, "search", args)
        payload = json.loads(raw)
        _check_read_error(payload)
        matches = payload.get("matches")
        if isinstance(matches, list):
            return {
                (str(item["source_id"]), str(item["path"]))
                for item in matches
                if isinstance(item, dict) and "source_id" in item and "path" in item
            }
        paths = payload.get("paths")
        if not isinstance(paths, list):
            raise ValueError("リモート検索結果の形式が不正です")
        result = {str(path) for path in paths}
        if source_id:
            return {(source_id, path) for path in result}
        return result

    if coordinator is None:
        return await _run_ssh_search()
    return await coordinator.submit(host, _run_ssh_search)


def _decode_root_info(raw: typing.Any) -> dict[str, dict[str, typing.Any]]:
    if isinstance(raw, dict):
        if "root" in raw or "portable_root" in raw or "source_id" in raw:
            return {str(raw.get("source_id", "")): dict(raw)}
        return {str(source_id): dict(info) for source_id, info in raw.items() if isinstance(info, dict)}
    if isinstance(raw, list):
        return {str(info.get("source_id", "")): dict(info) for info in raw if isinstance(info, dict) and "source_id" in info}
    return {}


def _decode_root_status(raw: typing.Any) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict):
        return {}
    if "status" in raw:
        return {str(raw.get("source_id", "")): dict(raw)}
    return {str(source_id): dict(status) for source_id, status in raw.items() if isinstance(status, dict)}


def _is_listed_remote_path(path: str) -> bool:

    return _bundle_kinds.is_listed_name(pathlib.PurePosixPath(path).name, main_exists=True)


class RemoteWatcher(resident_client.ResidentHelperClient):
    def __init__(self, host: str, state: BroadcastState) -> None:
        super().__init__(
            host,
            bootstrap=REMOTE_BOOTSTRAP,
            stream_limit=REMOTE_STREAM_LIMIT_BYTES,
            backoff=(REMOTE_BACKOFF_INITIAL_SEC, REMOTE_BACKOFF_MAX_SEC),
            logger=logger,
            exception_subject="watch",
            stderr_label="リモートwatch",
            connect_failure="リモートwatch失敗",
        )
        self.state = state
        self._retry_requested = asyncio.Event()

    async def request(
        self,
        op: str,
        args: dict[str, typing.Any],
        timeout: float = RPC_REQUEST_TIMEOUT_SEC,
    ) -> dict[str, typing.Any]:
        return await self._request(op, args, timeout=timeout)

    def retry(self) -> None:
        if not self.is_connected():
            self._retry_requested.set()

    async def _wait_before_reconnect(self) -> None:
        jittered = self._backoff * random.uniform(*REMOTE_BACKOFF_JITTER_RANGE)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._retry_requested.wait(), jittered)
        self._retry_requested.clear()

    async def _read_events(self, stream: asyncio.StreamReader) -> None:
        await self._process_stream(_iter_stream_lines(stream))

    async def _process_stream(self, lines: LineSource) -> None:
        async for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as error:
                logger.warning(
                    "リモートwatch JSON解析失敗 host=%s msg=%s pos=%d length=%d",
                    self.host,
                    error.msg,
                    error.pos,
                    len(line),
                )
                continue
            await self._handle_event(event)

    async def _handle_event(self, event: typing.Mapping[str, typing.Any]) -> None:
        kind = event.get("type")
        if kind == "snapshot":
            await self._handle_snapshot(event)
            return
        if kind == "upsert":
            entry = make_file_entry(self.host, event)
            async with self.state.lock:
                cached = self.state.remote_files.get(self.host, [])
                cached = [item for item in cached if (item.source_id, item.path) != (entry.source_id, entry.path)]
                if _is_listed_remote_path(entry.path):
                    cached.append(entry)
                self.state.remote_files[self.host] = cached
            await deliver_refresh(self.state)
            return
        if kind == "deleted":
            path = str(event.get("path", ""))
            source_id = str(event.get("source_id", event.get("source", "")))
            async with self.state.lock:
                cached = self.state.remote_files.get(self.host, [])
                self.state.remote_files[self.host] = [
                    item for item in cached if (item.source_id, item.path) != (source_id, path)
                ]
            await deliver_refresh(self.state)
            return
        if kind == "ping":
            return
        if kind == "response":
            if not isinstance(event.get("id"), int):
                logger.warning("リモートwatch 不正な応答id host=%s id=%r", self.host, event.get("id"))
            self._resolve_response(event)
            return
        logger.warning("リモートwatch 未知のイベント host=%s type=%r", self.host, kind)

    async def _handle_snapshot(self, event: typing.Mapping[str, typing.Any]) -> None:
        entries = [
            make_file_entry(self.host, item) for item in event.get("entries", []) if _is_listed_remote_path(str(item["path"]))
        ]
        host_info = event.get("host_info")
        has_root_info = "root_info" in event
        decoded_root_info = _decode_root_info(event.get("root_info"))
        has_root_status = "root_status" in event
        decoded_root_status = _decode_root_status(event.get("root_status"))
        async with self.state.lock:
            self.state.remote_files[self.host] = entries
            if isinstance(host_info, dict):
                self.state.host_info[self.host] = dict(host_info)
            if has_root_info:
                self.state.root_info[self.host] = decoded_root_info
            else:
                self.state.root_info.pop(self.host, None)
            if has_root_status:
                self.state.root_status[self.host] = decoded_root_status
            else:
                self.state.root_status.pop(self.host, None)
        await self._set_status("connected")
        self._mark_connected()
        await deliver_refresh(self.state)
        if isinstance(host_info, dict):
            await deliver_host_info(self.state, self.host, dict(host_info))
        if has_root_info:
            await deliver_root_info(self.state, self.host, decoded_root_info)
        if has_root_status:
            await deliver_root_status(self.state, self.host, decoded_root_status)

    async def _set_status(self, status: typing.Literal["connecting", "connected", "disconnected"]) -> None:
        async with self.state.lock:
            previous = self.state.host_status.get(self.host)
            self.state.host_status[self.host] = status
            if status == "disconnected":
                self.state.host_info.pop(self.host, None)
                self.state.root_info.pop(self.host, None)
                self.state.root_status.pop(self.host, None)
        if previous != status:
            await deliver_host_status(self.state, self.host, status)
            if status == "disconnected":
                await deliver_host_info(self.state, self.host, None)
                await deliver_root_info(self.state, self.host, None)
                await deliver_root_status(self.state, self.host, {})


async def _iter_stream_lines(stream: asyncio.StreamReader) -> typing.AsyncIterator[str]:
    """transportの上限によらず復元した各行をUTF-8でデコードする。"""
    async for chunk in stream_lines.iter_lines(stream):
        yield chunk.decode("utf-8", errors="replace")


def is_safe_remote_relpath(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = pathlib.PurePosixPath(rel).parts
    if any(part in ("", "..") for part in parts):
        return False
    return _bundle_kinds.is_viewable_name(parts[-1])
