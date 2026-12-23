import dataclasses
import hashlib
import json
import logging
import math
import os
import pathlib
import threading
import time
import typing

from agent_toolkit._atk import public_model_prices, session_record_format
from agent_toolkit._atk.serve import remote as _atk_serve_remote
from agent_toolkit._atk.serve import session_costs as _session_costs
from agent_toolkit._atk.serve import session_parents, session_watch
from agent_toolkit._atk.serve.sessions_events import deliver_refresh, schedule_delivery
from agent_toolkit._atk.serve.sessions_models import (
    DETAIL_CACHE_ENTRIES,
    DETAIL_RECORD_BYTES,
    LOCAL_LIST_REUSE_SEC,
    MAX_LIST_ENTRIES,
    SessionNotFoundError,
    SessionsContext,
    SessionSummary,
    _isoformat,
    _LocalListCache,
    _started_at,
    build_detail,
    read_record_tail,
)
from agent_toolkit._common import (
    agents_db,
    display_time,
    model_pricing,
    session_cost_records,
    session_cost_slim,
    session_launchers,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.session_record_paths import codex_record_roots, read_codex_record

logger = logging.getLogger("agent_toolkit._atk.serve.sessions")


def _local_entry(
    index: session_watch.RecordSummaryIndex, path: pathlib.Path, engine: str, session_id: str, host: str
) -> tuple[SessionSummary, bool | None, str | None]:
    """ローカルの記録1件を一覧の項目へ変換し、ユーザー発話の有無とCodexの親threadの識別子とともに返す。"""
    (cwd, started_at, has_user, parent_thread_id), st = index.summary(path, engine)
    if isinstance(st, OSError):
        summary = SessionSummary(
            engine=engine,
            host=host,
            cwd=cwd,
            first_user_message=None,
            session_id=session_id,
            path=str(path),
            started_at=started_at,
            updated_at=None,
            size=None,
            warning=f"記録の情報を取得できません: {st}",
        )
        return summary, has_user, parent_thread_id
    summary = SessionSummary(
        engine=engine,
        host=host,
        cwd=cwd,
        first_user_message=None,
        session_id=session_id,
        path=str(path),
        started_at=started_at,
        updated_at=_isoformat(st.st_mtime),
        size=st.st_size,
    )
    return summary, has_user, parent_thread_id


def list_local_sessions(context: SessionsContext) -> list[SessionSummary]:
    """ローカルの保存済みセッションを開始日時の新しい順に返す。  pyfltr: allow-comment

    Claude Codeはセッション本体と、metadataで親子を確定できるサブエージェントを含める。
    Codexは`<CODEX_HOME>/sessions/<年>/<月>/<日>/rollout-*<thread-id>.jsonl`と`<CODEX_HOME>/archived_sessions/rollout-*<thread-id>.jsonl`を対象とする。
    ユーザー発話の記録行を持たない記録は、件数上限による切り詰めより前に除外する。
    変更監視が動いている場合は、判定した発話の有無を監視側の判定へ引き継ぐ。
    サーバーの停止要求を受けた場合は記録1件ごとの確認で`ServeStopping`を送出して打ち切る。

    変更監視が動いている間は、一覧の集合か親子関係を変え得る変更がなければ前回の結果を再利用し、
    追記された記録の更新日時と大きさだけを取り直す。全件の走査は記録数千件で1秒前後かかるためである。
    """
    tracker = context.state.record_watch.tracker if context.state.record_watch is not None else None
    if tracker is not None:
        saved, context.state.saved_local_list = context.state.saved_local_list, None
        if context.state.local_list is None and saved is not None:
            context.state.local_list = _LocalListCache(tracker=tracker, entries=saved, scanned_at=-math.inf)
        reused = _reuse_local_list(context, tracker)
        if reused is not None:
            return reused
    with context.state.local_scan_lock:
        return _scan_local_sessions(context, tracker)


def _scan_local_sessions(context: SessionsContext, tracker: session_watch.RecordChangeTracker | None) -> list[SessionSummary]:
    scanned_at = time.monotonic()
    stop = context.state.stop_requested
    index = context.state.record_index
    index.begin_scan()
    collected: list[tuple[SessionSummary, bool | None, str | None]] = []
    for path in session_record_format.claude_session_records(context.claude_home):
        _atk_serve_remote.raise_if_stopping(stop)
        collected.append(_local_entry(index, path, "claude", path.stem, context.hostname))
        for agent_id, child_path, parent_path in session_record_format.claude_subagent_records(path):
            child, child_has_user, child_thread = _local_entry(index, child_path, "claude", agent_id, context.hostname)
            collected.append((dataclasses.replace(child, parent_path=parent_path), child_has_user, child_thread))
    for path in session_record_format.codex_session_records(context.codex_home):
        _atk_serve_remote.raise_if_stopping(stop)
        collected.append(_local_entry(index, path, "codex", session_record_format.codex_session_id(path), context.hostname))
    watch = context.state.record_watch
    if watch is not None:
        for entry, has_user, _ in collected:
            if has_user is not None:
                watch.tracker.prime(entry.path, has_user)

    kept = [(entry, parent_thread_id) for entry, has_user, parent_thread_id in collected if has_user is not False]
    links = session_parents.resolve_parent_paths(
        [
            session_parents.ParentSource(
                path=entry.path,
                engine=entry.engine,
                session_id=entry.session_id,
                subagent_parent_path=entry.parent_path,
                codex_parent_thread_id=parent_thread_id,
            )
            for entry, parent_thread_id in kept
        ],
        delegated_ids=lambda path, engine: index.delegated_ids(pathlib.Path(path), engine),
        launcher_of=session_launchers.launcher_reader(context.state_dir),
    )
    entries = []
    # runnerで動く担当は、起動の応答のIDと会話のIDが違う。  # pyfltr: allow-comment
    runner_labels = {
        conversation: agent.label for agent in agents_db.launched(context.state_dir) for conversation in agent.conversations
    }
    for entry, _ in kept:
        parent = links.get(entry.path)
        label = (
            index.delegation_labels(pathlib.Path(parent)).get(entry.session_id) or runner_labels.get(entry.session_id)
            if parent
            else None
        )
        entries.append(dataclasses.replace(entry, parent_path=parent, label=label))
    entries.sort(key=lambda entry: display_time.iso_sort_key(entry.started_at), reverse=True)
    limited = session_parents.limit_with_ancestors(
        entries, MAX_LIST_ENTRIES, path_of=lambda entry: entry.path, parent_of=lambda entry: entry.parent_path
    )
    messages = index.display_messages((pathlib.Path(entry.path), entry.engine) for entry in limited)

    index.finish_scan()
    result = [dataclasses.replace(entry, first_user_message=messages[entry.path]) for entry in limited]
    context.state.local_list = (
        _LocalListCache(tracker=tracker, entries=result, scanned_at=scanned_at) if tracker is not None else None
    )
    _save_local_list(context.state.local_list_path, result)
    if context.state.cost_warmer is not None:
        context.state.cost_warmer.request([(entry.engine, entry.path) for entry in result if entry.warning is None])
    return list(result)


def _load_local_list(path: pathlib.Path | None) -> list[SessionSummary] | None:
    if path is None:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return [SessionSummary(**item) for item in payload["sessions"]]
    except OSError, ValueError, KeyError, TypeError:
        return None


def _save_local_list(path: pathlib.Path | None, entries: list[SessionSummary]) -> None:
    """走査したローカル一覧を保存する。失敗は一覧の取得を失敗させない（次の起動が要求の中で走査するだけである）。"""
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps({"sessions": [entry.to_json() for entry in entries]}, ensure_ascii=False))
    except OSError as error:
        logger.debug("セッション一覧を保存できません: %s: %s", path, error)


def _reuse_local_list(context: SessionsContext, tracker: session_watch.RecordChangeTracker) -> list[SessionSummary] | None:
    state = context.state

    invalid, appended = tracker.take_list_changes()
    cache = state.local_list
    if cache is None or cache.tracker is not tracker or (invalid and state.watch_loop is None):
        return None
    if invalid or time.monotonic() - cache.scanned_at >= LOCAL_LIST_REUSE_SEC:
        _start_background_rescan(context, tracker, changed=invalid)
    entries = list(cache.entries)
    for position, entry in enumerate(entries):
        if entry.path not in appended:
            continue
        if entry.warning is not None:
            return None
        try:
            st = os.stat(entry.path)
        except OSError:
            return None

        entries[position] = dataclasses.replace(entry, updated_at=_isoformat(st.st_mtime), size=st.st_size)
    cache.entries = entries
    return list(entries)


def _start_background_rescan(context: SessionsContext, tracker: session_watch.RecordChangeTracker, *, changed: bool) -> None:
    state = context.state
    with state.local_rescan_flag_lock:
        if state.local_rescan_stopping:
            return
        if state.local_rescan_running:
            state.local_rescan_again = state.local_rescan_again or changed
            return
        state.local_rescan_running = True
        state.local_rescan_again = False

    def run() -> None:
        try:
            while True:
                previous = state.local_list.entries if state.local_list is not None else None
                with state.local_scan_lock:
                    scanned = _scan_local_sessions(context, tracker)
                loop = state.watch_loop
                if scanned != previous and loop is not None:
                    schedule_delivery(state, loop, lambda: deliver_refresh(state))
                with state.local_rescan_flag_lock:
                    if state.local_rescan_stopping or not state.local_rescan_again:
                        state.local_rescan_running = False
                        return
                    state.local_rescan_again = False
        except _atk_serve_remote.ServeStopping:
            pass
        except Exception:
            # 背景の走査の失敗では前回の一覧を使い続け、次の変更か上限時間を過ぎた要求で再び走査する。
            logger.warning(
                "セッション一覧の背景の再走査に失敗しました。前回の一覧を表示し続け、"
                "次に記録が変わった時か、%.0f秒を過ぎた後の一覧の取得で再走査します。",
                LOCAL_LIST_REUSE_SEC,
                exc_info=True,
            )
        with state.local_rescan_flag_lock:
            state.local_rescan_running = False

    with state.local_rescan_flag_lock:
        if state.local_rescan_stopping:
            state.local_rescan_running = False
            return
        state.local_rescan_thread = threading.Thread(target=run, name="atk-serve-session-rescan", daemon=True)
        state.local_rescan_thread.start()


def is_local_record_path(context: SessionsContext, raw: str) -> bool:
    if not raw or ".." in pathlib.PurePosixPath(raw).parts or not raw.endswith(session_record_format.RECORD_SUFFIX):
        return False
    try:
        target = pathlib.Path(raw).resolve()
    except OSError:
        return False
    for root in (context.claude_home / "projects", *codex_record_roots(context.codex_home)):
        try:
            target.relative_to(root.resolve())
        except ValueError, OSError:
            continue
        return True
    return False


def _read_record_file(raw_path: str) -> tuple[pathlib.Path, list[dict[str, typing.Any]], int, int]:
    path = pathlib.Path(raw_path)
    try:
        data, omitted = read_record_tail(path)
    except FileNotFoundError as error:
        raise SessionNotFoundError(raw_path) from error
    records, broken = session_record_format.parse_records(data.decode("utf-8", errors="replace"), include_positions=True)
    return path, records, broken, omitted


def _parsed_local_detail(context: SessionsContext, engine: str, raw_path: str) -> tuple[pathlib.Path, dict[str, typing.Any]]:
    if engine not in {"claude", "codex"} or not is_local_record_path(context, raw_path):
        raise SessionNotFoundError(raw_path)
    path = pathlib.Path(raw_path)
    try:
        if engine == "codex":
            path, (data, omitted) = read_codex_record(path, context.codex_home, read_record_tail)
        else:
            data, omitted = read_record_tail(path)
    except FileNotFoundError as error:
        raise SessionNotFoundError(raw_path) from error

    # 同じサイズ・更新時刻の上書きも区別する。Windowsのctimeは変更時刻ではなく作成時刻を示しうる。  pyfltr: allow-comment
    key = (engine, path)
    version = (omitted, hashlib.sha256(data).digest())
    cache = context.state.detail_cache
    with context.state.detail_cache_lock:
        cached = cache.get(key)
        if cached is not None and cached[0] == version:
            cache.move_to_end(key)
            return path, cached[1]
    records, broken = session_record_format.parse_records(data.decode("utf-8", errors="replace"), include_positions=True)
    base = build_detail(engine, records, broken_lines=broken, subagents=None, subagents_unavailable=False)
    base["omitted_bytes"] = omitted
    base["started_at"] = None if omitted else _started_at(engine, records)
    base["session_name"] = session_record_format.claude_session_name(records) if engine == "claude" else None
    with context.state.detail_cache_lock:
        cache[key] = (version, base)
        cache.move_to_end(key)
        while len(cache) > DETAIL_CACHE_ENTRIES:
            cache.popitem(last=False)
    return path, base


def read_local_detail(context: SessionsContext, engine: str, raw_path: str) -> dict[str, typing.Any]:
    path, base = _parsed_local_detail(context, engine, raw_path)
    detail = dict(base)
    detail["subagents"] = session_record_format.claude_subagents(path) if engine == "claude" else None
    detail["session_id"] = path.stem if engine == "claude" else session_record_format.codex_session_id(path)
    detail["host"] = context.hostname
    detail["path"] = str(path)
    if engine == "codex":
        detail["session_name"] = session_record_format.codex_thread_name(context.codex_home, detail["session_id"])
    detail["cost"] = None
    detail["cost_pending"] = True
    return detail


def read_local_cost(context: SessionsContext, engine: str, raw_path: str) -> dict[str, typing.Any]:
    if engine not in {"claude", "codex"} or not is_local_record_path(context, raw_path):
        raise SessionNotFoundError(raw_path)
    cached = context.state.family_costs.get(pathlib.Path(raw_path))
    if cached is not None:
        return cached
    started_ns = _session_costs.now_ns()
    estimated = estimate_local_family(
        engine,
        raw_path,
        claude_home=context.claude_home,
        codex_home=context.codex_home,
        state_dir=context.state_dir,
        slim=context.state.slim_records,
    )
    cost = dict(estimated.cost)
    context.state.family_costs.request_prices(cost)
    if estimated.reusable:
        context.state.family_costs.put(pathlib.Path(raw_path), estimated.members, cost, started_ns, prices=estimated.prices)
    return cost


def _preceding_codex_context(path: pathlib.Path, omitted: int) -> dict[str, typing.Any] | None:
    context = None
    with path.open("rb") as stream:
        while omitted > 0:
            line = stream.readline(omitted)
            if not line:
                return None
            omitted -= len(line)
            if b'"turn_context"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and entry.get("type") == "turn_context":
                context = entry
    return context


def estimate_local_family(
    engine: str,
    raw_path: str,
    *,
    claude_home: pathlib.Path,
    codex_home: pathlib.Path,
    state_dir: pathlib.Path | None,
    slim: session_cost_slim.SlimRecordStore,
) -> session_cost_records.DetailCost:
    """画面に示す推定費用を返す。表にないモデルは、保存済みの公開の単価で補う。  pyfltr: allow-comment"""
    prices = public_model_prices.load(None if state_dir is None else state_dir / "serve" / public_model_prices.FILENAME)
    with model_pricing.supplemented(prices.models):
        estimated = _estimate_family(
            engine, raw_path, claude_home=claude_home, codex_home=codex_home, state_dir=state_dir, slim=slim
        )
    return dataclasses.replace(estimated, prices=prices.identity)


def _estimate_family(
    engine: str,
    raw_path: str,
    *,
    claude_home: pathlib.Path,
    codex_home: pathlib.Path,
    state_dir: pathlib.Path | None,
    slim: session_cost_slim.SlimRecordStore,
) -> session_cost_records.DetailCost:
    path = pathlib.Path(raw_path)
    try:
        size = path.stat().st_size
    except FileNotFoundError as error:
        raise SessionNotFoundError(raw_path) from error
    if size > DETAIL_RECORD_BYTES:
        path, records, broken, omitted = _read_record_file(raw_path)
        if engine == "codex" and omitted and (context := _preceding_codex_context(path, omitted)):
            records.insert(0, context)
        return session_cost_records.estimate_detail_family(
            engine, path, records, include_descendants=False, broken_lines=broken + bool(omitted)
        )
    slim_records = slim.records(raw_path)
    if slim_records is not None:
        records, broken = [record.entry for record in slim_records], 0
    else:
        path, records, broken, _ = _read_record_file(raw_path)
    return session_cost_records.estimate_detail_family(
        engine,
        path,
        records,
        include_descendants=True,
        claude_home=claude_home,
        codex_home=codex_home,
        state_root=state_dir,
        broken_lines=broken,
        record_loader=slim.loader,
    )
