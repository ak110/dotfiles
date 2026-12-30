import asyncio
import base64
import json
import logging
import math
import pathlib
import socket
import threading
import time
import typing
import urllib.parse
import zlib

from agent_toolkit._atk import public_model_prices, session_record_format
from agent_toolkit._atk.serve import read_thread, session_watch
from agent_toolkit._atk.serve import session_costs as _session_costs
from agent_toolkit._atk.serve.sessions_events import (
    deliver_record,
    deliver_refresh,
    schedule_delivery,
    start_local_watch_async,
    stop_local_watch_async,
    subscribe,
    unsubscribe,
)
from agent_toolkit._atk.serve.sessions_local import (
    _load_local_list,
    _save_local_list,
    estimate_local_family,
    is_local_record_path,
    list_local_sessions,
    read_local_cost,
    read_local_detail,
)
from agent_toolkit._atk.serve.sessions_models import (
    DETAIL_RECORD_BYTES,
    LOCAL_LIST_REUSE_SEC,
    MAX_LIST_ENTRIES,
    OPERATION_TIMEOUT_SEC,
    REMOTE_BOOTSTRAP,
    REMOTE_LIST_LATE_REUSE_SEC,
    REMOTE_LIST_SAVE_SEC,
    REMOTE_LIST_WAIT_SEC,
    SEARCH_BATCH_START_SEC,
    SEARCH_SCAN_SEC,
    STDERR_EXCERPT_MAX_CHARS,
    HostSessions,
    RemoteList,
    SessionNotFoundError,
    SessionsContext,
    SessionsState,
    SessionSummary,
    SshRunner,
    _isoformat,
    _started_at,
    build_detail,
    record_matches,
)
from agent_toolkit._atk.serve.sessions_remote import (
    RemoteSessionClient,
    _remote_call,
    _remote_sessions,
    _remote_subagents,
    default_ssh_runner,
    is_safe_remote_record_path,
)
from agent_toolkit._atk.ssh.remote import read_failure_status
from agent_toolkit._common import display_time, session_cost_records, session_cost_slim, session_parents
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.async_operations import cancel_all, run_sync_operation

logger = logging.getLogger(__name__)


def create_context(
    *,
    hostname: str | None = None,
    claude_home: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    remote_hosts: typing.Iterable[str] | None = None,
    ssh_runner: SshRunner | None = None,
    state_dir: pathlib.Path | None = None,
) -> SessionsContext:
    resolved_hostname = hostname if hostname is not None else socket.gethostname()
    hosts = tuple(remote_hosts or ())
    if resolved_hostname in hosts:
        raise ValueError("ローカルホスト名がリモートホストの指定と重複しています")
    resolved_state_dir = state_dir if state_dir is not None else _state_paths.state_dir()
    state = SessionsState(
        record_index=session_watch.RecordSummaryIndex(cache_path=resolved_state_dir / "serve" / "session-summaries.json"),
        family_costs=_session_costs.FamilyCostCache(
            resolved_state_dir / "serve" / "session-costs.json", state_root=resolved_state_dir
        ),
        slim_records=session_cost_slim.SlimRecordStore(resolved_state_dir / "serve" / "cost-records"),
        local_list_path=resolved_state_dir / "serve" / "session-list.json",
    )
    state.saved_local_list = _load_local_list(state.local_list_path)
    state.slim_records.prune()
    state.host_status[resolved_hostname] = "connected"
    for host in hosts:
        state.host_status[host] = "connecting"
    return SessionsContext(
        hostname=resolved_hostname,
        claude_home=claude_home if claude_home is not None else _host_homes.claude_config_dir(),
        codex_home=codex_home if codex_home is not None else _host_homes.codex_home(),
        remote_hosts=hosts,
        runner=ssh_runner if ssh_runner is not None else default_ssh_runner,
        state=state,
        state_dir=resolved_state_dir,
    )


async def create_context_async(**kwargs: typing.Any) -> SessionsContext:
    return await run_sync_operation(create_context, **kwargs)


def _retrieve_exception(task: asyncio.Future[typing.Any]) -> None:
    if not task.cancelled():
        task.exception()


async def list_sessions(context: SessionsContext) -> tuple[list[SessionSummary], list[dict[str, str]]]:
    """同時に届いたリクエストごとに取得すると、ローカルの重い走査がスレッドで重なってGILを奪い合い、他の画面のリクエスト
    も待たされる。 pyfltr: allow-comment(判断の理由)
    """
    state = context.state
    task = state.list_task
    if task is None or task.done():
        task = asyncio.create_task(_collect_sessions(context))
        _track_read(state, task)
        task.add_done_callback(_retrieve_exception)
        state.list_task = task
    entries, warnings = await asyncio.shield(task)
    # 読んでいる間に外した端末の結果を除く。 pyfltr: allow-comment(判断の理由)
    hosts = {context.hostname, *context.remote_hosts}
    return [entry for entry in entries if entry.host in hosts], [item for item in warnings if item["host"] in hosts]


def _track_read(state: SessionsState, task: asyncio.Task[typing.Any]) -> None:
    state.list_reads.add(task)
    task.add_done_callback(state.list_reads.discard)


async def _recent_remote_sessions(context: SessionsContext, host: str) -> HostSessions:
    kept = context.state.remote_lists.get(host)
    if kept is None:
        kept = context.state.remote_lists[host] = await _saved_remote_list(context, host)
    if kept.read is None:
        client = context.state.clients.get(host)
        connected = client is not None and client.is_connected() and client.watching
        if kept.shown is not None and not (kept.changed or kept.appended):
            age = time.monotonic() - kept.received_at
            if (connected and kept.connected_read and age < LOCAL_LIST_REUSE_SEC) or (
                kept.overdue and age < REMOTE_LIST_LATE_REUSE_SEC
            ):
                return kept.shown
        kept.changed, kept.appended, kept.overdue = False, False, False
        kept.connected_read = connected
        kept.received_at = -math.inf
        kept.read = asyncio.create_task(_remote_sessions(context, host, previous=kept.shown))
        _track_read(context.state, kept.read)
        kept.read.add_done_callback(lambda done: _finish_remote_list(context.state, kept, done))
    read = kept.read
    if kept.shown is None:
        return await asyncio.shield(read)
    await asyncio.wait({read}, timeout=REMOTE_LIST_WAIT_SEC)
    if read.done():
        return read.result()
    kept.overdue = True
    return kept.shown


async def _saved_remote_list(context: SessionsContext, host: str) -> RemoteList:
    path = (
        (context.state_dir or _state_paths.state_dir())
        / "serve"
        / "remote-session-lists"
        / f"{urllib.parse.quote(host, safe='')}.json"
    )
    entries = await read_thread.run(_load_local_list, path)
    kept = RemoteList(path, None if entries is None else (entries, None))
    return context.state.remote_lists.setdefault(host, kept)


def _finish_remote_list(state: SessionsState, kept: RemoteList, done: asyncio.Task[HostSessions]) -> None:
    kept.read = None
    if done.cancelled() or done.exception() is not None:
        return
    result = done.result()
    outdated = kept.changed or (kept.overdue and result != kept.shown)
    kept.shown = result
    entries, warning = result
    if warning is None:
        kept.received_at = time.monotonic()
    if warning is None and time.monotonic() - kept.saved_at >= REMOTE_LIST_SAVE_SEC:
        kept.saved_at = time.monotonic()
        threading.Thread(target=_save_local_list, args=(kept.path, entries), name="atk-serve-remote-list", daemon=True).start()
    if outdated:
        # 取得の途中の変更は結果に入らないことがあるため、画面に読み直させる。 pyfltr: allow-comment(判断の理由)
        schedule_delivery(state, asyncio.get_running_loop(), lambda: deliver_refresh(state))


async def _collect_sessions(context: SessionsContext) -> tuple[list[SessionSummary], list[dict[str, str]]]:
    local_entries, remote_results = await asyncio.gather(
        read_thread.run(list_local_sessions, context),
        asyncio.gather(*(_recent_remote_sessions(context, host) for host in context.remote_hosts)),
    )
    entries: list[SessionSummary] = list(local_entries)
    warnings: list[dict[str, str]] = []
    for remote_entries, warning in remote_results:
        entries.extend(remote_entries)
        if warning is not None:
            warnings.append(warning)
    entries.sort(key=lambda entry: display_time.iso_sort_key(entry.started_at), reverse=True)

    limited = session_parents.limit_with_ancestors(
        entries,
        MAX_LIST_ENTRIES,
        path_of=lambda entry: json.dumps([entry.host, entry.path]),
        parent_of=lambda entry: json.dumps([entry.host, entry.parent_path]) if entry.parent_path else None,
    )
    return limited, warnings


def _search_local(context: SessionsContext, entries: list[SessionSummary], query: str) -> tuple[set[str], bool, list[str]]:
    found: set[str] = set()
    unavailable = False
    retry: list[str] = []
    deadline = time.monotonic() + SEARCH_SCAN_SEC
    for entry in entries:
        if not is_local_record_path(context, entry.path):
            unavailable = True
            continue
        try:
            if record_matches(pathlib.Path(entry.path), entry.engine, query, deadline=deadline):
                found.add(entry.path)
        except (OSError, ValueError) as error:
            status = read_failure_status(error)
            if status == 503:
                retry.append(entry.path)
            elif status != 404:
                unavailable = True
    return found, unavailable, retry


type SearchTargets = dict[str, list[str] | None]


def _search_path_batches(paths: list[str]) -> typing.Iterator[list[str]]:
    batch: list[str] = []
    for path in paths:
        if batch and len(json.dumps([*batch, path], ensure_ascii=False).encode()) > 1800:
            yield batch
            batch = []
        batch.append(path)
    if batch:
        yield batch


async def search_sessions(
    context: SessionsContext, query: str, targets: SearchTargets | None = None
) -> tuple[list[SessionSummary], list[str], SearchTargets]:
    entries, warnings = await list_sessions(context)
    by_host: dict[str, list[SessionSummary]] = {}
    for entry in entries:
        if targets is not None:
            if entry.host not in targets:
                continue
            requested = targets[entry.host]
            if requested is not None and entry.path not in requested:
                continue
        by_host.setdefault(entry.host, []).append(entry)
    encoded_query = base64.b64encode(query.encode("utf-8")).decode("ascii")
    denied: set[str] = set()
    retry: SearchTargets = {}
    for warning in warnings:
        host = warning["host"]
        by_host.pop(host, None)
        if targets is not None and host not in targets:
            continue
        if warning.get("retryable") == "true":
            retry[host] = targets.get(host) if targets is not None else None
        else:
            denied.add(host)

    async def search_host(host: str, candidates: list[SessionSummary]) -> list[SessionSummary]:
        if host == context.hostname:
            paths, unavailable, retry_paths = await read_thread.run(_search_local, context, candidates, query)
            if unavailable:
                denied.add(host)
            if retry_paths:
                retry[host] = retry_paths
        else:
            paths = set()
            requested = None if targets is None else targets[host]
            batches = [None] if requested is None else list(_search_path_batches(requested))
            retry_paths = []
            started = time.monotonic()
            for batch in batches:
                if batch is not None and time.monotonic() - started >= SEARCH_BATCH_START_SEC:
                    retry_paths.extend(batch)
                    continue
                args = {"query": encoded_query}
                if batch is not None:
                    args["paths"] = base64.b64encode(json.dumps(batch, ensure_ascii=False).encode()).decode("ascii")
                try:
                    response = await _remote_call(context, host, "search", args)
                except Exception as error:  # noqa: BLE001  # 失敗を分類し、再試行か警告へ振り分ける
                    if read_failure_status(error) == 503:
                        if batch is None:
                            retry[host] = None
                        else:
                            retry_paths.extend(batch)
                    else:
                        denied.add(host)
                    continue
                supplied = response.get("paths")
                if not isinstance(supplied, list) or not all(isinstance(path, str) for path in supplied):
                    denied.add(host)
                    continue
                paths.update(supplied)
                failed = response.get("retry_paths")
                if isinstance(failed, list):
                    candidates_by_path = {entry.path for entry in candidates}
                    retry_paths.extend(path for path in failed if isinstance(path, str) and path in candidates_by_path)
                if response.get("unavailable") or (response.get("incomplete") and failed is None):
                    denied.add(host)
            if retry_paths:
                retry[host] = list(dict.fromkeys(retry_paths))
        return [entry for entry in candidates if entry.path in paths]

    results = await asyncio.gather(*(search_host(host, candidates) for host, candidates in by_host.items()))
    current = {context.hostname, *context.remote_hosts}
    return (
        [entry for matches in results for entry in matches if entry.host in current],
        sorted(denied & current),
        {host: paths for host, paths in retry.items() if host in current},
    )


async def session_detail(context: SessionsContext, engine: str, host: str, path: str) -> dict[str, typing.Any]:
    if engine not in {"claude", "codex"}:
        raise SessionNotFoundError(f"未知の実行系です: {engine}")
    if host == context.hostname:
        return await read_thread.run(read_local_detail, context, engine, path)
    if host not in context.remote_hosts:
        raise SessionNotFoundError(f"未知のホストです: {host}")
    if not is_safe_remote_record_path(path):
        raise SessionNotFoundError(path)
    path_b64 = base64.b64encode(path.encode("utf-8")).decode("ascii")
    arguments = {"path": path_b64, "compress": "zlib"}
    prices = await read_thread.run(context.state.family_costs.public_prices)
    if prices.models:
        arguments["prices"] = base64.b64encode(public_model_prices.dumps(prices).encode("utf-8")).decode("ascii")
    payload = await _remote_call(context, host, "read", arguments)
    subagents, subagents_unavailable = _remote_subagents(engine, payload)

    def parsed() -> tuple[list[dict[str, typing.Any]], dict[str, typing.Any]]:
        records, broken = session_record_format.parse_records(_remote_record_bytes(payload, host), include_positions=True)
        return records, build_detail(
            engine, records, broken_lines=broken, subagents=subagents, subagents_unavailable=subagents_unavailable
        )

    records, detail = await read_thread.run(parsed)
    moved = payload.get("path")
    if isinstance(moved, str) and is_safe_remote_record_path(moved):
        path = moved
    pure_path = pathlib.PureWindowsPath(path) if "\\" in path else pathlib.PurePosixPath(path)
    detail["session_id"] = pure_path.stem
    detail["host"] = host
    detail["path"] = path
    detail["omitted_bytes"] = payload.get("omitted_bytes", 0)
    detail["started_at"] = None if detail["omitted_bytes"] else _started_at(engine, records)
    # Codexのスレッド名はロールアウトの記録に無く、リモートホストの`session_index.jsonl`をヘルパーが読んで返す。
    # pyfltr: allow-comment(外部制約)
    thread_name = payload.get("thread_name")
    detail["session_name"] = (
        session_record_format.claude_session_name(records)
        if engine == "claude"
        else (thread_name if isinstance(thread_name, str) and thread_name.strip() else None)
    )

    detail["cost"] = payload.get("cost")
    if isinstance(detail["cost"], dict):
        await read_thread.run(context.state.family_costs.request_prices, detail["cost"])
    return detail


def _remote_record_bytes(payload: dict[str, typing.Any], host: str) -> bytes:
    compressed = payload.get("data_zlib")
    if compressed is None:
        return base64.b64decode(str(payload["data"]))
    if "data" in payload or not isinstance(compressed, str):
        raise ValueError(f"リモートの記録本文の応答が不正です: host={host}")
    try:
        decompressor = zlib.decompressobj()
        data = decompressor.decompress(base64.b64decode(compressed, validate=True), DETAIL_RECORD_BYTES)
    except (ValueError, zlib.error) as error:
        raise ValueError(f"リモートの記録本文を展開できません: host={host}") from error
    if not decompressor.eof or decompressor.unconsumed_tail or decompressor.unused_data:
        raise ValueError(f"リモートの記録本文の圧縮データが不正か、上限を超えます: host={host}")
    return data


async def session_cost(context: SessionsContext, engine: str, host: str, path: str) -> dict[str, typing.Any]:
    if host != context.hostname:
        raise SessionNotFoundError(f"推定費用を別に取得できるのはローカルの記録だけです: {host}")
    return await read_thread.run(read_local_cost, context, engine, path)


async def host_status(context: SessionsContext) -> dict[str, str]:
    async with context.state.lock:
        return dict(context.state.host_status)


def start_remote_clients(context: SessionsContext) -> None:
    for host in context.remote_hosts:
        if host in context.state.clients:
            continue
        client = RemoteSessionClient(host, context.state)
        context.state.clients[host] = client
        context.state.tasks.append(asyncio.create_task(client.run(), name=host))


async def stop_remote_clients(context: SessionsContext) -> None:
    # 取得は、待つ要求や画面がなくなっても続く。止めないと、停止の後にSSHを始める。 pyfltr: allow-comment(判断の理由)
    _, errors = await asyncio.gather(cancel_all(context.state.list_reads), cancel_all(context.state.tasks))
    context.state.tasks.clear()
    context.state.clients.clear()
    if errors:
        raise BaseExceptionGroup("リモートのセッション監視の停止に失敗した", errors)


__all__ = [
    "MAX_LIST_ENTRIES",
    "OPERATION_TIMEOUT_SEC",
    "REMOTE_BOOTSTRAP",
    "RemoteSessionClient",
    "STDERR_EXCERPT_MAX_CHARS",
    "SessionNotFoundError",
    "SessionSummary",
    "SessionsContext",
    "SessionsState",
    "SshRunner",
    "_isoformat",
    "_remote_call",
    "deliver_record",
    "deliver_refresh",
    "estimate_local_family",
    "is_local_record_path",
    "is_safe_remote_record_path",
    "list_local_sessions",
    "read_local_cost",
    "read_local_detail",
    "session_cost_records",
    "session_record_format",
    "session_watch",
    "start_local_watch_async",
    "stop_local_watch_async",
    "subscribe",
    "unsubscribe",
]
