# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
"""`atk serve`のセッション画面が使うリモートホスト側ヘルパー。

操作種別はargvで受け取る（`list`・`read`・`serve`）。
`list`は保存済みセッションの一覧を、`read`は1件の記録本文とサブエージェント記録の一覧、Codexの記録ではthread名をJSONで返す。
`search`は一覧の範囲で記録本文を検索し、一致するパスだけを返す。
`serve`はstdinから行区切りJSONのRPCを受け取り、同じ内容をstdoutへ返す常駐モードとする。
`serve`は記録のrootの変更も監視し、一覧の再取得と記録1件の更新の通知を同じstdoutへ行で書く。

保存先の規約と記録の形式は、サーバー側と同じ`agent_toolkit._atk.session_record_format`で解釈する。
子セッションの解析と、一覧の判定・変更監視も、同じリポジトリの共通モジュールを読み込む。
ユーザー発話の記録行を持たない記録は一覧から除外する。
"""

import base64
import concurrent.futures
import contextlib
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
    process_loop_intervene,
    process_loop_remote,
    session_parents,
    session_watch,
    sessions_models,
)
from agent_toolkit._atk.serve.remote import ReadFailure, read_failure_diagnostic, read_failure_payload, read_failure_status  # noqa: E402
from agent_toolkit._common import (  # noqa: E402
    host_homes,
    model_pricing,
    session_cost_records,  # noqa: E402
    session_launchers,
    state_paths,
)
from agent_toolkit._common.session_record_paths import codex_record_roots, read_codex_record

MAX_LIST_ENTRIES = 2000
_SCAN_OPS = frozenset({"list", "search"})


def _entry(index: session_watch.RecordSummaryIndex, path: pathlib.Path, engine: str, session_id: str) -> dict[str, typing.Any]:
    """一覧の1件を組み立てる。読み取れない情報は`None`のままとする。

    `has_user_message`と`codex_parent_thread_id`は除外と親子付けの判定材料であり、`_list_payload`が応答から取り除く。
    """
    (cwd, started_at, has_user, parent_thread_id), st = index.summary(path, engine)
    if isinstance(st, OSError):
        return {
            "engine": engine,
            "session_id": session_id,
            "cwd": cwd,
            "_record_path": str(path),
            "first_user_message": None,
            "path": None,
            "size": None,
            "started_at": started_at,
            "updated_at": None,
            "warning": f"記録の情報を取得できません: {st}",
            "has_user_message": has_user,
            "codex_parent_thread_id": parent_thread_id,
        }
    return {
        "engine": engine,
        "session_id": session_id,
        "cwd": cwd,
        "_record_path": str(path),
        "first_user_message": None,
        "path": str(path),
        "size": st.st_size,
        "started_at": started_at,
        "updated_at": st.st_mtime,
        "warning": None,
        "has_user_message": has_user,
        "codex_parent_thread_id": parent_thread_id,
    }


def _list_payload(
    tracker: session_watch.RecordChangeTracker | None = None,
    index: session_watch.RecordSummaryIndex | None = None,
) -> dict[str, typing.Any]:
    if index is None:
        index = session_watch.RecordSummaryIndex()
    index.begin_scan()
    entries: list[dict[str, typing.Any]] = []
    for path in session_record_format.claude_session_records(host_homes.claude_config_dir()):
        entries.append(_entry(index, path, "claude", path.stem))
        for agent_id, child_path, parent_path in session_record_format.claude_subagent_records(path):
            child = _entry(index, child_path, "claude", agent_id)
            child["parent_path"] = parent_path
            entries.append(child)
    for path in session_record_format.codex_session_records(host_homes.codex_home()):
        entries.append(_entry(index, path, "codex", session_record_format.codex_session_id(path)))
    kept: list[dict[str, typing.Any]] = []
    for entry in entries:
        has_user = entry.pop("has_user_message")
        if tracker is not None and has_user is not None and isinstance(entry.get("path"), str):
            tracker.prime(entry["path"], has_user)

        if has_user is not False:
            kept.append(entry)
    entries = kept
    links = session_parents.resolve_parent_paths(
        [
            session_parents.ParentSource(
                path=entry["path"],
                engine=entry["engine"],
                session_id=entry["session_id"],
                subagent_parent_path=entry.get("parent_path"),
                codex_parent_thread_id=entry.get("codex_parent_thread_id"),
            )
            for entry in entries
            if isinstance(entry.get("path"), str)
        ],
        delegated_ids=lambda path, engine: index.delegated_ids(pathlib.Path(path), engine),
        launcher_of=session_launchers.launcher_reader(_state_dir()),
    )
    index.finish_scan()
    for entry in entries:
        entry.pop("codex_parent_thread_id", None)
        parent_path = links.get(entry["path"]) if isinstance(entry.get("path"), str) else None
        if parent_path is not None:
            entry["parent_path"] = parent_path
            entry["label"] = index.delegation_labels(pathlib.Path(parent_path)).get(entry["session_id"])
    entries.sort(key=lambda item: item["started_at"] or "", reverse=True)
    limited = session_parents.limit_with_ancestors(
        entries, MAX_LIST_ENTRIES, path_of=lambda item: item.get("path"), parent_of=lambda item: item.get("parent_path")
    )
    messages = index.display_messages((pathlib.Path(entry["_record_path"]), entry["engine"]) for entry in limited)
    limited = [
        {
            **{key: value for key, value in entry.items() if key != "_record_path"},
            "first_user_message": messages[entry["_record_path"]],
        }
        for entry in limited
    ]
    return {"host": socket.gethostname(), "entries": limited}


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
    deadline = time.monotonic() + sessions_models.OPERATION_TIMEOUT_SEC["search"]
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
    """指定パスの記録本文をbase64で返す。サブエージェント記録の一覧も同時に返す。 pyfltr: allow-comment

    `compress`に`zlib`を渡すと、圧縮して小さくなる場合に限り、本文をzlibで圧縮して`data_zlib`で返す。
    転送の待ちを減らすためである。圧縮を知らない古いサーバーは`compress`を要求しないため、従来の`data`を受け取る。
    `prices_b64`は、表にないモデルの推定費用を補う公開の単価で、画面のホストが持つものを受け取る。
    """
    raw = base64.b64decode(path_b64).decode("utf-8")
    if not _is_safe_record_path(raw):
        raise ValueError("invalid record path")
    path = pathlib.Path(raw)
    codex_home = host_homes.codex_home()
    # Codexがthreadをアーカイブ・解除すると、記録は同じファイル名で他方の保存先へ移る。  pyfltr: allow-comment
    path, (data, omitted) = read_codex_record(path, codex_home, sessions_models.read_record_tail)
    records, broken = session_record_format.parse_records(data.decode("utf-8", errors="replace"))
    engine = (
        "codex" if any(path.resolve().is_relative_to(root.resolve()) for root in codex_record_roots(codex_home)) else "claude"
    )
    payload: dict[str, typing.Any] = {
        "path": str(path),
        "omitted_bytes": omitted,
        # サブエージェント記録がない場合も空のリストを返す。応答が本欄を持つこと自体を、
        # 本欄を返さないヘルパーとサーバー側が区別する根拠とするためである。
        "subagents": session_record_format.claude_subagents(path) or [],
    }
    prices = public_model_prices.loads(base64.b64decode(prices_b64).decode("utf-8") if prices_b64 else "")
    with model_pricing.supplemented(prices.models):
        payload["cost"] = session_cost_records.estimate_detail_cost(
            engine,
            path,
            records,
            include_descendants=not omitted,
            broken_lines=broken + bool(omitted),
        )
    compressed = zlib.compress(data, 1) if compress == "zlib" else None
    if compressed is not None and len(compressed) < len(data):
        payload["data_zlib"] = base64.b64encode(compressed).decode("ascii")
    else:
        payload["data"] = base64.b64encode(data).decode("ascii")
    if engine == "codex":
        # Codexのthread名はロールアウトの記録に無く、このホストの`session_index.jsonl`だけが持つ。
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


def _agent_listing(include_terminated: bool) -> list[dict[str, typing.Any]]:  # noqa: FBT001
    # セッション記録だけを読む起動では、エージェントの状態管理を読み込まない。pyfltr: allow-comment
    from agent_toolkit._agents_server.session_listing import serve_agent_listing

    return [dict(row) for row in serve_agent_listing(include_terminated=include_terminated)]


def _agents_payload(
    op: str,
    tracker: session_watch.RecordChangeTracker | None = None,
    record_index: agent_records.AgentRecordIndex | None = None,
) -> dict[str, typing.Any]:
    roots = _agent_listing(op == "agents-list-all")
    claude_home, codex_home, ids = host_homes.claude_config_dir(), host_homes.codex_home(), agent_records.agent_ids(roots)
    try:
        if record_index is None:
            records = agent_records.locate_agent_records(claude_home, codex_home, ids)
        else:
            records = record_index.locate(claude_home, codex_home, ids, tracker)
    except OSError:
        records = None
    # pyfltr: allow-comment 根の題名はこのホストの記録からしか読めないため、serveのホストと同じ規則でここで付ける。
    if records is not None:
        _TITLES.attach(roots, records)
    return {"roots": roots, "records": records}


def _read_failure(error: Exception) -> ReadFailure:
    result = read_failure_payload(error)
    if result["read_failure_kind"] == "unknown":
        result["error"] = read_failure_diagnostic(error)
    return result


def _handle_request(
    req: dict[str, typing.Any],
    tracker: session_watch.RecordChangeTracker | None = None,
    index: session_watch.RecordSummaryIndex | None = None,
    record_index: agent_records.AgentRecordIndex | None = None,
) -> dict[str, typing.Any]:
    req_id = req.get("id")
    op = req.get("op")
    if not isinstance(req_id, int):
        return {"type": "response", "id": -1, "ok": False, "error": "invalid id"}
    try:
        if op == "list":
            return {"type": "response", "id": req_id, "ok": True, **_list_payload(tracker, index)}
        if op in {"agents-list", "agents-list-all"}:
            return {"type": "response", "id": req_id, "ok": True, **_agents_payload(op, tracker, record_index)}
        if op == "search":
            payload = _search_payload(str(req.get("query", "")), tracker, index, str(req.get("paths", "")))
            return {"type": "response", "id": req_id, "ok": True, **payload}
        if op == "read":
            compress, prices = (value if isinstance(value := req.get(key), str) else None for key in ("compress", "prices"))
            payload = _read_payload(str(req.get("path", "")), compress=compress, prices_b64=prices)
            return {"type": "response", "id": req_id, "ok": True, **payload}
        if op in process_loop_remote.OPS:
            return {"type": "response", "id": req_id, "ok": True, **process_loop_remote.payload(op, req)}
        if op in process_loop_intervene.OPS:
            return {"type": "response", "id": req_id, "ok": True, **process_loop_intervene.payload(op, req)}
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
    """stdinの行区切りJSONリクエストへ応答し、記録の変更を通知する常駐モード。 pyfltr: allow-comment

    RPCプロトコル（行区切りJSON）:
        リクエスト（stdin）: {"id":<int>, "op":"list"}
                            または{"id":<int>, "op":"read", "path":"<base64絶対パス>"
                              [, "compress":"zlib"][, "prices":"<base64のJSON>"]}
                            または{"id":<int>, "op":"search", "query":"<base64検索語>"}
        応答（stdout）:
            成功: {"type":"response", "id":<int>, "ok":true, ...}
            失敗: {"type":"response", "id":<int>, "ok":false, "error":"<msg>"}
        変更通知（stdout）:
            一覧の再取得: {"type":"refresh"}
            記録1件の更新: {"type":"record", "engine":"claude"|"codex", "path":"<絶対パス>"}
    起動直後に`{"type":"ready","host":...}`を1行出力し、呼び出し側の接続確立の契機とする。

    記録の全件を走査する一覧と検索は初回に数十秒かかる（2026-12-05のeuryaleで一覧88秒、エージェント一覧0.4秒）。
    エージェント一覧と記録1件の読み取りは別の列で処理し、走査の完了待ちで操作ごとの応答上限を超えないようにする。
    走査の列は索引を共有するため直列に保つ。応答の順序は要求と一致しなくてよく、呼び出し側はidで対応付ける。
    process-loopの集計はヘルパーのホストのatkを起動して最長50秒かかるため、さらに別の列で1件ずつ処理し、
    稼働の照会（5秒の上限）と記録の読み取りを待たせない。
    介入の起動、対象の取得、終了待ちの操作もヘルパーのホストのatkを起動するため、別の列で処理する。
    エージェント一覧の識別子から記録パスへの対応は、変更監視が記録の集合の変化を観測するまで再利用する。
    画面は一覧を数秒ごとに取得し直し、全記録の列挙は記録の総数に比例するためである。監視を起動できないときは要求ごとに列挙する。
    """
    watch, tracker = _start_watch()
    index = session_watch.RecordSummaryIndex()
    record_index = agent_records.AgentRecordIndex() if watch is not None else None
    scans = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    reads = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    collects = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    interventions = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    closed = threading.Event()

    def respond(req: dict[str, typing.Any]) -> None:
        try:
            _emit(_handle_request(req, tracker, index, record_index))
        except BrokenPipeError:
            closed.set()

    _emit({"type": "ready", "host": socket.gethostname()})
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
            elif op in process_loop_intervene.OPS or op in (process_loop_drain.OP, process_loop_glatasks.OP):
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
    if op in {"agents-list", "agents-list-all"}:
        return _agents_payload(op)
    if op in process_loop_remote.OPS:
        return process_loop_remote.payload(op, process_loop_remote.cli_args(op, sys.argv[2:]))
    return None


def main() -> int:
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
