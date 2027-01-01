# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///

import base64
import concurrent.futures
import contextlib
import io
import json
import pathlib
import socket
import sys
import threading
import time
import typing
import zlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from agent_toolkit._atk import public_model_prices, session_record_format  # noqa: E402
from agent_toolkit._atk.serve import (  # noqa: E402
    agent_records,
    process_loop_drain,
    process_loop_glatasks,
    process_loop_remote,
    session_watch,
    sessions_models,
)
from agent_toolkit._atk.ssh.remote import ReadFailure, read_failure_diagnostic, read_failure_payload, read_failure_status  # noqa: E402
from agent_toolkit._common import (  # noqa: E402
    host_homes,
    model_pricing,
    session_cost_records,  # noqa: E402
    session_launchers,
    session_parents,
    state_paths,
)
from agent_toolkit._common.session_record_paths import codex_record_roots, read_codex_record

MAX_LIST_ENTRIES = 2000
_SCAN_OPS = frozenset({"list", "search"})


def _list_payload(
    tracker: session_watch.RecordChangeTracker | None = None,
    index: session_watch.RecordSummaryIndex | None = None,
) -> dict[str, typing.Any]:
    if index is None:
        index = session_watch.RecordSummaryIndex()
    collected = index.collect(
        host_homes.claude_config_dir(), host_homes.codex_home(), tracker, full_every=sessions_models.LOCAL_LIST_REUSE_SEC
    )
    kept = [record for record in collected if record.fields[2] is not False]
    links = session_parents.resolve_parent_paths(
        [record.parent_source for record in kept if not isinstance(record.stat, OSError)],
        delegated_ids=index.delegated_ids,
        launcher_of=session_launchers.launcher_reader(_state_dir()),
    )
    index.finish_scan()
    kept.sort(key=lambda record: record.fields[1] or "", reverse=True)

    def parent_of(record: session_watch.CollectedRecord) -> str | None:
        return links.get(record.path, record.subagent_parent_path)

    limited = session_parents.limit_with_ancestors(
        kept,
        MAX_LIST_ENTRIES,
        path_of=lambda record: None if isinstance(record.stat, OSError) else record.path,
        parent_of=parent_of,
    )
    messages = index.display_messages((pathlib.Path(record.path), record.engine) for record in limited)
    entries = []
    for record in limited:
        cwd, started_at, _, _ = record.fields
        stat = None if isinstance(record.stat, OSError) else record.stat
        entry: dict[str, typing.Any] = {
            "engine": record.engine,
            "session_id": record.session_id,
            "cwd": cwd,
            "path": record.path if stat is not None else None,
            "size": stat.st_size if stat is not None else None,
            "started_at": started_at,
            "updated_at": stat.st_mtime if stat is not None else None,
            "warning": f"記録の情報を取得できません: {record.stat}" if stat is None else None,
            "first_user_message": messages[record.path],
        }
        if (parent := parent_of(record)) is not None:
            entry["parent_path"] = parent
        if (linked := links.get(record.path)) is not None:
            entry["label"] = index.delegation_labels(pathlib.Path(linked)).get(record.session_id)
        entries.append(entry)
    return {"host": socket.gethostname(), "entries": entries}


def _state_dir() -> pathlib.Path | None:
    try:
        return state_paths.state_dir()
    except ImportError:
        return None


def _is_safe_record_path(raw: str) -> bool:
    if not raw:
        return False
    pure_path = pathlib.PureWindowsPath(raw) if "\\" in raw else pathlib.PurePosixPath(raw)
    if not pure_path.is_absolute() or ".." in pure_path.parts:
        return False
    if not raw.endswith(session_record_format.RECORD_SUFFIX):
        return False
    try:
        target = pathlib.Path(raw).resolve()
    except OSError:
        return False
    for root in (host_homes.claude_config_dir() / "projects", *codex_record_roots(host_homes.codex_home())):
        try:
            target.relative_to(root.resolve())
        except ValueError, OSError:
            continue
        return True
    return False


def _search_payload(
    query_b64: str,
    tracker: session_watch.RecordChangeTracker | None = None,
    index: session_watch.RecordSummaryIndex | None = None,
    paths_b64: str = "",
) -> dict[str, typing.Any]:
    query = base64.b64decode(query_b64, validate=True).decode("utf-8").strip().casefold()
    if not 0 < len(query) <= 1024:
        raise ValueError("検索語は1〜1024文字で指定してください")
    paths = []
    selected = json.loads(base64.b64decode(paths_b64, validate=True)) if paths_b64 else None
    if selected is not None and (not isinstance(selected, list) or not all(isinstance(path, str) for path in selected)):
        raise ValueError("検索対象が不正です")
    targets = set(selected) if selected is not None else None
    unavailable = False
    retry_paths = []
    deadline = time.monotonic() + sessions_models.SEARCH_SCAN_SEC
    for entry in _list_payload(tracker, index)["entries"]:
        raw = entry.get("path")
        if not isinstance(raw, str) or not _is_safe_record_path(raw):
            unavailable = True
            continue
        if targets is not None and raw not in targets:
            continue
        try:
            if sessions_models.record_matches(pathlib.Path(raw), entry["engine"], query, deadline=deadline):
                paths.append(raw)
        except (OSError, ValueError) as error:
            status = read_failure_status(error)
            if status == 503:
                retry_paths.append(raw)
            elif status != 404:
                unavailable = True
    return {
        "paths": paths,
        "incomplete": bool(unavailable or retry_paths),
        "unavailable": unavailable,
        "retry_paths": retry_paths,
    }


def _read_payload(path_b64: str, *, compress: str | None = None, prices_b64: str | None = None) -> dict[str, typing.Any]:
    raw = base64.b64decode(path_b64).decode("utf-8")
    if not _is_safe_record_path(raw):
        raise ValueError("invalid record path")
    path = pathlib.Path(raw)
    codex_home = host_homes.codex_home()
    # Codexがスレッドをアーカイブ・解除すると、記録は同じファイル名で他方の保存先へ移る。 pyfltr: allow-comment(外部制約)
    path, (data, omitted) = read_codex_record(path, codex_home, sessions_models.read_record_tail)
    records, broken = session_record_format.parse_records(data)
    engine = (
        "codex" if any(path.resolve().is_relative_to(root.resolve()) for root in codex_record_roots(codex_home)) else "claude"
    )
    payload: dict[str, typing.Any] = {
        "path": str(path),
        "omitted_bytes": omitted,
        "subagents": session_record_format.claude_subagents(path) or [],
    }
    prices = public_model_prices.loads(base64.b64decode(prices_b64).decode("utf-8") if prices_b64 else "")
    with model_pricing.supplemented(prices.models):
        payload["cost"] = session_cost_records.estimate_detail_family(
            engine,
            path,
            records,
            include_descendants=not omitted,
            broken_lines=broken + bool(omitted),
        ).cost
    compressed = zlib.compress(data, 1) if compress == "zlib" else None
    if compressed is not None and len(compressed) < len(data):
        payload["data_zlib"] = base64.b64encode(compressed).decode("ascii")
    else:
        payload["data"] = base64.b64encode(data).decode("ascii")
    if engine == "codex":
        payload["thread_name"] = session_record_format.codex_thread_name(
            codex_home, session_record_format.codex_session_id(path)
        )
    return payload


_STDOUT_LOCK = threading.Lock()


def _emit(payload: dict[str, typing.Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False)
    with _STDOUT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


_TITLES = agent_records.TitleCache()


def _agent_listing() -> list[dict[str, typing.Any]]:
    from agent_toolkit._agents_server.session_listing import serve_agent_listing

    return [dict(row) for row in serve_agent_listing()]


def _agents_payload(
    tracker: session_watch.RecordChangeTracker | None = None,
    record_index: agent_records.AgentRecordIndex | None = None,
) -> dict[str, typing.Any]:
    from agent_toolkit._atk import usage_review

    roots = _agent_listing()
    claude_home, codex_home, ids = host_homes.claude_config_dir(), host_homes.codex_home(), agent_records.agent_ids(roots)
    try:
        if record_index is None:
            records = agent_records.locate_agent_records(claude_home, codex_home, ids)
        else:
            records = record_index.locate(claude_home, codex_home, ids, tracker)
    except OSError:
        records = None
    if records is not None:
        _TITLES.attach(roots, records)
    issues = usage_review.display_issues()
    return {"roots": roots, "records": records, **({"allocation_issues": issues} if issues else {})}


def _read_failure(error: Exception) -> ReadFailure:
    result = read_failure_payload(error)
    if result["read_failure_kind"] == "unknown":
        result["error"] = read_failure_diagnostic(error)
    return result


def _handle_request(
    req: typing.Any,
    tracker: session_watch.RecordChangeTracker | None = None,
    index: session_watch.RecordSummaryIndex | None = None,
    record_index: agent_records.AgentRecordIndex | None = None,
) -> dict[str, typing.Any]:
    if not isinstance(req, dict) or not isinstance(req_id := req.get("id"), int):
        return {"type": "response", "id": -1, "ok": False, "error": "invalid request"}
    op = req.get("op")
    try:
        if op == "list":
            return {"type": "response", "id": req_id, "ok": True, **_list_payload(tracker, index)}
        if op == "agents-list":
            return {"type": "response", "id": req_id, "ok": True, **_agents_payload(tracker, record_index)}
        if op == "search":
            payload = _search_payload(str(req.get("query", "")), tracker, index, str(req.get("paths", "")))
            return {"type": "response", "id": req_id, "ok": True, **payload}
        if op == "read":
            compress, prices = (value if isinstance(value := req.get(key), str) else None for key in ("compress", "prices"))
            payload = _read_payload(str(req.get("path", "")), compress=compress, prices_b64=prices)
            return {"type": "response", "id": req_id, "ok": True, **payload}
        if op in process_loop_remote.OPS:
            return {"type": "response", "id": req_id, "ok": True, **process_loop_remote.payload(op, req)}
        if op == process_loop_drain.OP:
            return {"type": "response", "id": req_id, "ok": True, **process_loop_drain.payload(req)}
        if op == process_loop_glatasks.OP:
            return {"type": "response", "id": req_id, "ok": True, **process_loop_glatasks.payload()}
        return {"type": "response", "id": req_id, "ok": False, "error": f"unknown op: {op}"}
    except Exception as error:  # noqa: BLE001  # RPC境界。失敗を応答の失敗情報へ変換する
        return {
            "type": "response",
            "id": req_id,
            "ok": False,
            **_read_failure(error),
        }


def _start_watch() -> tuple[session_watch.RecordWatch | None, session_watch.RecordChangeTracker]:

    def on_flush(refresh: bool, records: list[tuple[str, str]]) -> None:

        with contextlib.suppress(OSError):
            if refresh:
                _emit({"type": session_watch.REFRESH_TYPE})
            for engine, path in records:
                _emit({"type": session_watch.RECORD_TYPE, "engine": engine, "path": path})

    tracker = session_watch.RecordChangeTracker(
        [
            (host_homes.claude_config_dir() / "projects", "claude"),
            *((root, "codex") for root in codex_record_roots(host_homes.codex_home())),
        ],
        on_flush,
    )
    watch = session_watch.RecordWatch(tracker)
    try:
        watch.start()
    except (ImportError, OSError) as error:
        sys.stderr.write(f"warn: session record watch unavailable: {error}\n")
        return None, tracker
    return watch, tracker


def _serve() -> int:
    """記録の全件を走査する一覧と検索は初回に数十秒かかる（2026-12-05のeuryaleで一覧88秒、エージェント一覧0.4秒）。
    エージェント一覧と記録1件の読み取りは別の列で処理し、走査の完了待ちで操作ごとの応答上限を超えないようにする。
    pyfltr: allow-comment(判断の理由)
    """
    watch, tracker = _start_watch()
    index = session_watch.RecordSummaryIndex()
    record_index = agent_records.AgentRecordIndex() if watch is not None else None
    scans = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    reads = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    collects = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    counts = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    interventions = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    closed = threading.Event()

    def respond(req: typing.Any) -> None:
        try:
            _emit(_handle_request(req, tracker if watch is not None else None, index, record_index))
        except BrokenPipeError:
            closed.set()

    _emit({"type": "ready", "host": socket.gethostname(), "watching": watch is not None})
    try:
        for raw in sys.stdin:
            if closed.is_set():
                return 0
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as error:
                _emit({"type": "response", "id": -1, "ok": False, "error": f"json: {error}"})
                continue
            op = req.get("op") if isinstance(req, dict) else None
            if op in _SCAN_OPS:
                queue = scans
            elif op == process_loop_remote.STATUS:
                queue = collects
            elif op == process_loop_remote.REPOSITORIES:
                queue = counts
            elif op in (process_loop_drain.OP, process_loop_glatasks.OP):
                queue = interventions
            else:
                queue = reads
            queue.submit(respond, req)
    except BrokenPipeError:
        return 0
    finally:
        scans.shutdown()
        reads.shutdown()
        collects.shutdown()
        counts.shutdown()
        interventions.shutdown()
        if watch is not None:
            watch.stop()
    return 0


def _single_read(op: str) -> dict[str, typing.Any] | None:
    if op == "list":
        return _list_payload()
    if op == "search" and len(sys.argv) in {3, 4}:
        paths = sys.argv[3] if len(sys.argv) > 3 else ""
        return _search_payload(sys.argv[2], paths_b64=paths)
    if op == "read" and len(sys.argv) >= 3:
        compress, prices = (*sys.argv[3:5], None, None)[:2]
        return _read_payload(sys.argv[2], compress=compress, prices_b64=prices)
    if op == "agents-list":
        return _agents_payload()
    if op in process_loop_remote.OPS:
        return process_loop_remote.payload(op, process_loop_remote.cli_args(op, sys.argv[2:]))
    return None


def main() -> int:
    # セッション記録にはUTF-8にできない絵文字の片割れが入ることがあり、1件のために応答の全体を失わない。
    # pyfltr: allow-comment(外部制約)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")
    if len(sys.argv) < 2:
        sys.stderr.write("missing operation\n")
        return 2
    op = sys.argv[1]
    if op == "serve":
        return _serve()
    if op == "read" and len(sys.argv) < 3:
        sys.stderr.write("missing path\n")
        return 2
    try:
        payload = _single_read(op)
    except Exception as error:  # noqa: BLE001  # CLI境界。失敗を失敗情報へ変換する
        payload = _read_failure(error)
    if payload is None:
        sys.stderr.write(f"unknown operation: {op}\n")
        return 2
    json.dump(payload, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
