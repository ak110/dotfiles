from __future__ import annotations

import dataclasses
import datetime
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, NotRequired, ReadOnly, TypedDict, cast

from agent_toolkit._agents_server import (
    allocation_trigger,
    context_usage,
    delegation_ownership,
    owner_lost,
    result_projection,
    result_types,
    retained_results,
    shared_layout,
    turn_state,
)
from agent_toolkit._common import (
    agents_db,
    display_time,
    session_activity,
    session_registry,
    session_registry_state,
    status_reader,
    task_documents,
)
lazy from agent_toolkit._atk.loop_state import orchestrator_identity, state_file


class ActivitySummary(TypedDict):
    running: int
    idle: int


class ListingRow(TypedDict):
    conversation_id: NotRequired[ReadOnly[str | None]]
    display_parent_id: NotRequired[ReadOnly[str | None]]
    label: NotRequired[ReadOnly[str]]
    model: NotRequired[ReadOnly[str | None]]
    effort: NotRequired[ReadOnly[str | None]]
    last_action: NotRequired[ReadOnly[str]]
    owner_status_file: NotRequired[ReadOnly[object]]
    path_only: NotRequired[ReadOnly[bool]]
    progress: NotRequired[ReadOnly[str]]
    session_id: str
    result_available: bool
    status: NotRequired[ReadOnly[object]]
    host_session_id: NotRequired[ReadOnly[str | None]]
    started_at: NotRequired[ReadOnly[object]]
    engine: NotRequired[ReadOnly[object]]
    error: NotRequired[object]


class Release(TypedDict):
    reason: session_registry.ReleaseReason | None
    at: str | None
    next_action: str


class RegistryRow(ListingRow):
    status: result_types.SessionStatus
    cwd: str
    engine: str
    model: str | None
    effort: str | None
    connection: session_registry.ConnectionLabel
    model_type: str | None
    launch_kind: task_documents.LaunchKind
    started_at: NotRequired[str]
    last_action: NotRequired[str]
    released: NotRequired[Release]
    next_action: NotRequired[str]
    ownership: NotRequired[Literal["owner_lost"]]
    recorded_processes: NotRequired[list[owner_lost.RecordedProcess]]
    owner_root_session_id: NotRequired[str | None]
    stranded_notice_count: NotRequired[int]


class RetainedRow(ListingRow, result_projection.Activity):
    status: status_reader.EndStatus
    owner_status_file: object
    agent_message: NotRequired[object]


class ChildRow(TypedDict):
    id: str
    record_id: NotRequired[str]
    path_only: NotRequired[bool]
    engine: object
    depth: int
    name: str
    running: bool
    action: str
    status: str
    elapsed: str | None
    usage: str | None
    retry_detail: str | None
    retry_count: str | None


class RootDetails(session_activity.RootActivity):
    elapsed: NotRequired[str | None]
    name: NotRequired[str]


class RootRow(RootDetails):
    id: str
    root: Literal[True]
    children: list[ChildRow]


type Groups = list[tuple[str, list[ListingRow]]]
type BranchRow = tuple[tuple[bool, ...], ListingRow]


_RIGHT_SEPARATOR = " · "
_IDLE_SECONDS = 60


def idle_status(session: Mapping[str, Any]) -> str | None:
    seconds = session.get("seconds_since_activity")
    if session.get("status") == "running" and isinstance(seconds, int) and seconds >= _IDLE_SECONDS:
        return f"idle({seconds}s)"
    return None


def activity_summary(sessions: Iterable[Mapping[str, Any]]) -> ActivitySummary:
    summary: ActivitySummary = {"running": 0, "idle": 0}
    for session in sessions:
        if session.get("status") == "running":
            summary["idle" if idle_status(session) else "running"] += 1
    return summary


def add_activity_summary(row: dict[str, Any], summary: ActivitySummary | dict[str, int]) -> None:
    if any(summary.values()):
        row["summary"] = summary


def list_groups(
    *,
    human: bool,
    root_session_id: str | None,
    include_terminated: bool,
    logical_owner: str | None = None,
) -> Groups:
    living_roots = session_activity.living_root_session_ids() if human else frozenset()
    if human:
        agent_rows = agents_db.rows_by_owner(unsettled=not include_terminated)
        root_ids = sorted(set(shared_layout.list_root_session_ids()) | living_roots | set(agent_rows))
        groups = [(root_id, load_sessions(root_id, agent_rows=agent_rows.get(root_id, ()))) for root_id in root_ids]
    else:
        root_ids = [root_session_id] if root_session_id else []
        agent_rows = agents_db.rows_by_owner(unsettled=not include_terminated, owner_root=root_session_id) if root_ids else {}
        groups = [(root_id, load_sessions(root_id, agent_rows=agent_rows.get(root_id, ()))) for root_id in root_ids]
    groups = _with_running_registry_sessions(groups, root_session_id=root_session_id, logical_owner=logical_owner, human=human)
    if not human and logical_owner is not None:
        groups = _list_logical_children(logical_owner, root_session_id, groups)
    if not include_terminated:
        groups = [
            (root_id, [s for s in sessions if s.get("status") in {"starting", "running"} or s.get("result_available") is True])
            for root_id, sessions in groups
        ]
    return [(root_id, sessions) for root_id, sessions in groups if sessions or root_id in living_roots]


_REGISTRY_SCAN_SECONDS = 24 * 60 * 60


def _with_running_registry_sessions(
    groups: Groups,
    *,
    root_session_id: str | None,
    logical_owner: str | None,
    human: bool,
) -> Groups:
    directory = session_registry.registry_directory()
    if not directory.is_dir():
        return groups
    listed = {row["session_id"] for _, sessions in groups for row in sessions}
    roots = {root_id for root_id, _ in groups}
    if root_session_id:
        roots.add(root_session_id)
    added: dict[str, list[RegistryRow]] = {}
    recent = datetime.datetime.now(datetime.UTC).timestamp() - _REGISTRY_SCAN_SECONDS
    for path in directory.glob("*.json"):
        session_id = path.stem
        if session_id in listed or not shared_layout.valid_session_id(session_id):
            continue
        try:
            if path.stat().st_mtime < recent:
                continue
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError, ValueError:
            continue
        if not isinstance(raw, dict) or raw.get("terminal") is not False or raw.get("status") != "running":
            continue
        owner_root = raw.get("owner_root_session_id")
        launcher = raw.get(session_registry.LAUNCHER_KEY)
        matched_root: str | None = None
        if human:
            matched_root = owner_root if isinstance(owner_root, str) and owner_root else None
        elif isinstance(owner_root, str) and owner_root in roots:
            matched_root = owner_root
        elif logical_owner is not None and launcher == logical_owner:
            matched_root = root_session_id or (owner_root if isinstance(owner_root, str) and owner_root else logical_owner)
        if matched_root is None:
            continue
        resolution = session_registry.resolve(session_id)
        if resolution.phase not in session_registry.ACTIVE_PHASES:
            continue
        row = _registry_row(session_id, matched_root, resolution)
        if row is not None:
            added.setdefault(matched_root, []).append(row)
    if not added:
        return groups
    by_root = {root_id: list(sessions) for root_id, sessions in groups}
    for root_id, rows in added.items():
        merged = [*by_root.get(root_id, []), *rows]
        merged.sort(key=lambda item: display_time.iso_sort_key(item.get("started_at", "")))
        by_root[root_id] = merged
    return list(by_root.items())


def _list_logical_children(owner: str, root: str | None, groups: Groups) -> Groups:
    transfers = delegation_ownership.children(owner)
    transferred = {grant.session_id for grant in transfers}
    outgoing = {grant.session_id for grant in delegation_ownership.physical_children(owner) if grant.owner != owner}
    sessions = {
        row["session_id"]: row for _, group in groups for row in group if row["session_id"] not in outgoing | transferred
    }
    sources: dict[tuple[str, str], dict[str, ListingRow]] = {}
    for transfer in transfers:
        route = (transfer.source_root, transfer.source_writer)
        if route not in sources:
            sources[route] = {row["session_id"]: row for row in load_sessions(route[0], owner_status_file=route[1])}
        if row := transferred_session(transfer, projected=sources[route]):
            sessions[transfer.session_id] = row
    return [(root or owner, sorted(sessions.values(), key=lambda item: display_time.iso_sort_key(item.get("started_at", ""))))]


def transferred_session(
    transfer: delegation_ownership.Transfer, *, projected: Mapping[str, ListingRow] | None = None
) -> ListingRow | None:
    root, writer, identifier = transfer.source_root, transfer.source_writer, transfer.session_id
    if projected is None:
        projected = {row["session_id"]: row for row in load_sessions(root, owner_status_file=writer)}
    return (
        projected.get(identifier)
        or retained_session(root, identifier, owner_status_file=writer)
        or registry_session(identifier, root, physical_root=root)
    )


def tree_rows(
    groups: Groups,
    *,
    restrict_roots: bool = False,
) -> list[str | tuple[str, ListingRow]]:
    rows: list[str | tuple[str, ListingRow]] = []
    for root_id, branch_rows in _resolve_host_trees(groups, restrict_roots=restrict_roots):
        rows.append(f"root {root_id}")
        for branches, session in branch_rows:
            prefix = "".join("   " if last else "│  " for last in branches[:-1])
            marker = "└─ " if branches[-1] else "├─ "
            rows.append((f"{prefix}{marker}{session['session_id']}", session))
    return rows


def _is_unrooted_auto_review(session: ListingRow) -> bool:
    return session.get("label") in allocation_trigger.ROLES and not session.get("display_parent_id")


def _is_allowed_root(
    root_id: str,
    supervisor: str | None,
    living_roots: frozenset[str],
    activities: dict[str, session_activity.RootActivity],
    *,
    seated_convs: frozenset[str],
    has_non_auto_member: bool,
) -> bool:
    if supervisor is not None and root_id == supervisor:
        return True
    if root_id in living_roots:
        return True
    activity = activities.get(root_id)
    if activity is None:
        activity = session_activity.root_activity(root_id)
        activities[root_id] = activity
    if "engine" in activity:
        return True
    if not has_non_auto_member:
        return False
    if agents_db.is_agent_id(root_id) or root_id in seated_convs:
        return False
    return session_registry.resolve(root_id).resume_info is None


def _resolve_host_trees(
    groups: Groups,
    *,
    restrict_roots: bool,
    activities: dict[str, session_activity.RootActivity] | None = None,
) -> list[tuple[str, list[BranchRow]]]:
    by_id: dict[str, ListingRow] = {}
    owner_of: dict[str, str] = {}
    conv_to_id: dict[str, str] = {}
    root_order: list[str] = []
    for root_id, sessions in groups:
        if root_id not in root_order:
            root_order.append(root_id)
        for session in sessions:
            sid = session["session_id"]
            if sid in by_id:
                continue
            by_id[sid] = session
            owner_of[sid] = root_id
            if isinstance(conv := session.get("conversation_id"), str) and conv:
                conv_to_id[conv] = sid

    if by_id and agents_db.exists():
        seeds: set[str] = set()
        for sid, session in by_id.items():
            for candidate in (session.get("host_session_id"), session.get("display_parent_id"), owner_of.get(sid)):
                if isinstance(candidate, str) and candidate and candidate not in by_id and candidate not in conv_to_id:
                    seeds.add(candidate)
        if seeds:
            for ancestor_id, (ancestor_owner, ancestor_row, ancestor_convs) in agents_db.ancestor_rows(seeds).items():
                if ancestor_id not in by_id:
                    by_id[ancestor_id] = cast(
                        ListingRow,
                        {
                            **ancestor_row,
                            "status": "",
                            "result_available": False,
                            "path_only": True,
                        },
                    )
                    owner_of[ancestor_id] = ancestor_owner
                for conv in ancestor_convs:
                    conv_to_id.setdefault(conv, ancestor_id)
                if isinstance(conv := ancestor_row.get("conversation_id"), str) and conv:
                    conv_to_id.setdefault(conv, ancestor_id)
                if ancestor_owner and ancestor_owner not in root_order:
                    root_order.append(ancestor_owner)

    def resolve_agent(candidate: object) -> str | None:
        if not isinstance(candidate, str) or not candidate:
            return None
        if candidate in by_id:
            return candidate
        return conv_to_id.get(candidate)

    parent_of: dict[str, str | None] = {}
    for sid, session in by_id.items():
        found = (
            resolve_agent(session.get("host_session_id"))
            or resolve_agent(session.get("display_parent_id"))
            or resolve_agent(owner_of.get(sid))
        )
        parent_of[sid] = None if found == sid else found

    def breaks_cycle(sid: str) -> str | None:
        seen = {sid}
        cursor = parent_of[sid]
        while cursor is not None:
            if cursor in seen:
                return None
            seen.add(cursor)
            cursor = parent_of[cursor]
        return parent_of[sid]

    for sid in list(parent_of):
        parent_of[sid] = breaks_cycle(sid)

    root_of: dict[str, str] = {}
    for sid in by_id:
        top = sid
        while (parent := parent_of[top]) is not None:
            top = parent
        top_row = by_id[top]
        display_parent = top_row.get("display_parent_id")
        if isinstance(display_parent, str) and display_parent and resolve_agent(display_parent) is None:
            root_id = display_parent
        else:
            root_id = owner_of[top]
        root_of[sid] = root_id
        if root_id not in root_order:
            root_order.append(root_id)

    living_roots = session_activity.living_root_session_ids() if restrict_roots else frozenset()
    supervisor = orchestrator_identity.supervisor() if restrict_roots else None
    seated_convs = agents_db.seated_conversations() if restrict_roots else frozenset()
    activity_cache = {} if activities is None else activities

    non_auto_roots = {
        root_of[sid] for sid, session in by_id.items() if not session.get("path_only") and not _is_unrooted_auto_review(session)
    }

    keep: set[str] = set()
    for sid, session in by_id.items():
        if session.get("path_only"):
            continue
        if restrict_roots and not _is_allowed_root(
            root_of[sid],
            supervisor,
            living_roots,
            activity_cache,
            seated_convs=seated_convs,
            has_non_auto_member=root_of[sid] in non_auto_roots,
        ):
            continue
        cursor: str | None = sid
        while cursor is not None and cursor not in keep:
            keep.add(cursor)
            cursor = parent_of[cursor]

    grouped_children: dict[str, dict[str | None, list[ListingRow]]] = {}
    ordered_keep = [sid for sid in by_id if sid in keep]
    for sid in sorted(ordered_keep, key=lambda item: display_time.iso_sort_key(by_id[item].get("started_at", ""))):
        root_id = root_of[sid]
        parent = parent_of[sid]
        grouped_children.setdefault(root_id, {}).setdefault(parent if parent in keep else None, []).append(by_id[sid])

    result: list[tuple[str, list[BranchRow]]] = []
    seen_roots: set[str] = set()
    for root_id in [*root_order, *sorted(living_roots)]:
        if root_id in seen_roots:
            continue
        seen_roots.add(root_id)
        if restrict_roots and not _is_allowed_root(
            root_id,
            supervisor,
            living_roots,
            activity_cache,
            seated_convs=seated_convs,
            has_non_auto_member=root_id in non_auto_roots,
        ):
            continue
        children_map = grouped_children.get(root_id)
        if not children_map and root_id not in living_roots:
            continue
        attached: set[str] = set()
        rows: list[BranchRow] = []
        if children_map:
            _append_children(children_map, None, (), attached, rows)
        result.append((root_id, rows))
    return result


def serve_agent_listing() -> list[RootRow]:
    groups = list_groups(human=True, root_session_id=None, include_terminated=False)
    now = datetime.datetime.now(datetime.UTC)
    roots: list[RootRow] = []
    supervisor = orchestrator_identity.supervisor()
    activities: dict[str, session_activity.RootActivity] = {}
    for root_id, branch_rows in _resolve_host_trees(groups, restrict_roots=True, activities=activities):
        children: list[ChildRow] = []
        for branches, session in branch_rows:
            name = session_name(session)
            path_only = bool(session.get("path_only"))
            details = session_status(session, now)
            child: ChildRow = {
                "id": session["session_id"],
                "engine": session.get("engine"),
                "depth": len(branches),
                "name": name,
                "running": False if path_only else session.get("status") == "running",
                "action": details.action,
                "status": details.status,
                "elapsed": details.elapsed,
                "usage": details.usage,
                "retry_detail": details.retry_detail,
                "retry_count": details.retry_count,
            }
            if path_only:
                child["path_only"] = True
            if isinstance(conversation := session.get("conversation_id"), str):
                child["record_id"] = conversation
            children.append(child)
        root: RootDetails = {**(activities.get(root_id) or session_activity.root_activity(root_id))}
        started_at = root.pop("started_at", None)
        if started_at is not None:
            root["elapsed"] = _elapsed(started_at, now)
        if root_id == supervisor:
            root["name"] = "process-loop"
            root["status"] = "稼働中" if state_file.is_running(orchestrator_identity.supervisor_directory()) else "終了"
        elif root["status"] == "不明":
            root["status"] = "終了"
        roots.append({"id": root_id, **root, "children": children, "root": True})
    return roots


def _append_children(
    children: dict[str | None, list[ListingRow]],
    owner: str | None,
    branches: tuple[bool, ...],
    attached: set[str],
    rows: list[BranchRow],
) -> None:
    entries = children.get(owner, [])
    for index, session in enumerate(entries):
        session_id = str(session["session_id"])
        if session_id in attached:
            continue
        attached.add(session_id)
        path = (*branches, index == len(entries) - 1)
        rows.append((path, session))
        _append_children(children, session_id, path, attached, rows)


def session_name(session: Mapping[str, Any]) -> str:
    label = session.get("label") or session.get("launch_kind") or "session"
    engine = session.get("engine") or ""
    model = session.get("model") or ""
    effort = session.get("effort") or ""
    speed = "@fast" if engine == "codex" and session.get("fast_mode") is True else ""
    connection = session.get("connection")
    payment = "" if connection == "subscription" else f":{connection if connection in ('credits', 'payg') else 'unknown'}"
    if model:
        detail = f"{engine}:{model}" if engine else str(model)
        if effort:
            detail += f"/{effort}"
        detail += speed + (payment if engine else "")
    elif engine:
        detail = f"{engine}{speed}{payment}"
    else:
        detail = str(session.get("model_type") or "")
    return f"{label} ({detail})" if detail else str(label)


@dataclasses.dataclass(frozen=True)
class SessionStatus:
    action: str
    status: str
    elapsed: str | None
    usage: str | None
    retry_detail: str | None = None
    retry_count: str | None = None


def session_status(session: Mapping[str, Any], now: datetime.datetime) -> SessionStatus:
    if session.get("path_only"):
        return SessionStatus("", "", None, None)
    status = str(session.get("status") or "")
    raw_error = session.get("api_error") if status == "running" else None
    api_error = raw_error if isinstance(raw_error, dict) and raw_error.get("type") else None
    tokens = context_usage.format_tokens(session.get("context_tokens"), session.get("context_window"))
    retry_detail = None
    retry_count = None
    elapsed = _elapsed(session.get("started_at"), now)
    if api_error is not None and api_error.get("type") == turn_state.USAGE_LIMIT_ERROR_TYPE:
        description = f"利用上限の解除待ち {api_error.get('limit_type') or '?'}"
        remaining = _elapsed(now, api_error.get("resets_at"))
        retry_detail = f"解除まで{remaining}" if remaining is not None else "解除時刻確認中"
        elapsed = _elapsed(api_error.get("first_at"), now)
    elif api_error is not None:
        description = f"API再試行 {api_error['type']}"
        http_status = api_error.get("http_status")
        retry_detail = f"HTTP {http_status}" if http_status else ""
        elapsed = _elapsed(api_error.get("first_at"), now)
        if api_error.get("count"):
            retry_count = f"{api_error['count']}回"
    else:
        description = str(session.get("last_action") or session.get("progress") or "")
    return SessionStatus(" ".join(description.split()), status, elapsed, tokens, retry_detail, retry_count)


def status_parts(session: Mapping[str, Any], now: datetime.datetime) -> tuple[str, str]:
    fields = session_status(session, now)
    if fields.retry_detail is not None:
        right = (fields.retry_detail or "HTTP ?", fields.elapsed or "?", fields.retry_count, fields.usage)
    else:
        right = (fields.elapsed, fields.usage, idle_status(session) or fields.status)
    return fields.action, _RIGHT_SEPARATOR.join(part for part in right if part)


def _elapsed(start: object, end: object) -> str | None:
    moments: list[datetime.datetime] = []
    for value in (start, end):
        if isinstance(value, datetime.datetime):
            moment = value
        elif isinstance(value, str):
            try:
                moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return None
        moments.append(moment if moment.tzinfo is not None else moment.replace(tzinfo=datetime.UTC))
    seconds = int((moments[1] - moments[0]).total_seconds())
    if seconds < 0:
        return None
    if seconds >= 3600:
        return f"{seconds // 3600}h{seconds % 3600 // 60}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60}s"
    return f"{seconds}s"


def load_sessions(
    root_session_id: str, *, owner_status_file: str | None = None, agent_rows: Sequence[dict[str, Any]] | None = None
) -> list[ListingRow]:
    by_id = status_reader.load_root(root_session_id, owner_status_file=owner_status_file, agent_rows=agent_rows).sessions
    for session in by_id.values():
        if agents_db.is_agent_id(session["session_id"]):
            add_output_activity(session)
            continue
        apply_owner_exit(session)
        session["result_available"] = (
            retained_results.read_retained_result(
                root_session_id,
                session["session_id"],
                owner_status_file=owner_status_file,
                expected_turn_seq=session.get("turn_seq"),
                expected_finalized_at=session.get("finalized_at"),
            )
            is not None
        )
        add_output_activity(session)
    return sorted(
        cast(Iterable[ListingRow], by_id.values()), key=lambda session: display_time.iso_sort_key(session.get("started_at", ""))
    )


def apply_owner_exit(session: dict[str, Any]) -> None:
    if session.get("status") != "running":
        return
    identifier = session["session_id"]
    if not shared_layout.valid_session_id(identifier):
        return
    resolution = session_registry.resolve(identifier)
    turn = session.get("turn_seq")
    if type(turn) is not int or resolution.recorded_turn_seq != turn:
        return
    if status_reader.owner_processes_exited(identifier, resolution):
        session["status"] = "interrupted"
        session["error"] = result_projection.resolution_interruption_error(resolution)


def add_output_activity(session: dict[str, Any] | RetainedRow) -> None:
    updated_at = session.get("updated_at")
    output_updated_at = session.get("output_updated_at")
    started_at = session.get("started_at")
    raw_api_error = session.get("api_error") if isinstance(session.get("api_error"), dict) else None
    activity = result_projection.activity_projection(
        updated_at=updated_at if isinstance(updated_at, str) else None,
        output_updated_at=output_updated_at if isinstance(output_updated_at, str) else None,
        started_at=started_at if isinstance(started_at, str) else None,
        api_error=raw_api_error,
    )
    if raw_api_error is not None and isinstance(projected := activity.get("api_error"), dict):
        raw_map = cast(Mapping[str, Any], raw_api_error)
        projected_map = cast(dict[str, Any], projected)
        for key in ("first_at", "count"):
            if raw_map.get(key) is not None:
                projected_map[key] = raw_map[key]
    session.update(**activity)


def retained_session(root_session_id: str, session_id: str, *, owner_status_file: str | None = None) -> RetainedRow | None:
    result = retained_results.read_retained_result(root_session_id, session_id, owner_status_file=owner_status_file)
    if result is None:
        return None
    stored = result.get("session")
    session = stored if isinstance(stored, dict) and stored.get("session_id") == session_id else {}
    row: RetainedRow = {
        **session,
        "session_id": session_id,
        "status": result["status"],
        "owner_status_file": result.get("owner_status_file"),
        "result_available": True,
    }
    if "agent_message" in result:
        row["agent_message"] = result["agent_message"]
    if result_projection.nonempty_error(result.get("error")):
        row["error"] = result["error"]
    add_output_activity(row)
    return row


RELEASED_ACTION = "解放済み"
RELEASED_NEXT_ACTION = "結果は保持していない。続けるなら`atk agents send-message`で同じsession_idへ指示を送る"


ENDED_LIMIT = 10

ENDED_OMITTED_NEXT_ACTION = "省いた担当も、session_idが分かれば`atk agents show`で確かめ、`atk agents send-message`で継続できる"


def with_released(groups: Groups) -> Groups:
    listed = {row["session_id"] for _, sessions in groups for row in sessions}
    roots = {root_id for root_id, _ in groups}
    added: dict[str, list[RegistryRow]] = {}
    for path in session_registry.registry_directory().glob("*.json"):
        if path.stem in listed or not shared_layout.valid_session_id(path.stem) or agents_db.is_agent_id(path.stem):
            continue
        resolution = session_registry.resolve(path.stem)
        root = resolution.owner_root_session_id
        if resolution.phase in session_registry.RELEASED_PHASES and root in roots:
            row = _registry_row(path.stem, root, resolution)
            if row is not None:
                added.setdefault(root, []).append(row)
    # 担当を足してから登録に後任を書くため、登録より先に読むと、取り込みの途中の担当を見落として二重に出す。
    # pyfltr: allow-comment(判断の理由)
    seated = agents_db.seated_conversations() if added else frozenset()
    return [
        (
            root_id,
            sorted(
                [*sessions, *(row for row in added.get(root_id, []) if row["session_id"] not in seated)],
                key=lambda item: display_time.iso_sort_key(item.get("started_at", "")),
            ),
        )
        for root_id, sessions in groups
    ]


def _oldest_ended(sessions: Iterable[ListingRow]) -> list[ListingRow]:
    """動作中と、未受領の結果があるものを除き、終わりが古い順に並べる。 pyfltr: allow-comment(判断の理由)"""

    def ended_at(row: Mapping[str, Any]) -> Any:
        released = (row.get("released") or {}).get("at")
        return display_time.iso_sort_key(
            released or row.get("finalized_at") or row.get("updated_at") or row.get("started_at", "")
        )

    ended = [row for row in sessions if row.get("status") not in {"starting", "running"} and not row["result_available"]]
    return sorted(ended, key=ended_at)


def _without(groups: Groups, dropped: Iterable[ListingRow]) -> tuple[Groups, int]:
    names = {row["session_id"] for row in dropped}
    return [(root, [row for row in rows if row["session_id"] not in names]) for root, rows in groups], len(names)


def limit_ended(groups: Groups) -> tuple[Groups, int]:
    return _without(groups, [row for _, sessions in groups for row in _oldest_ended(sessions)[:-ENDED_LIMIT]])


def drop_oldest_ended(groups: Groups, count: int) -> tuple[Groups, int]:
    return _without(groups, _oldest_ended(row for _, sessions in groups for row in sessions)[: max(count, 0)])


def registry_session(session_id: str, root_session_id: str | None, *, physical_root: str | None = None) -> RegistryRow | None:
    if not shared_layout.valid_session_id(session_id):
        return None
    resolution = session_registry.resolve(session_id)
    if physical_root is not None and resolution.owner_root_session_id != physical_root:
        return None
    return _registry_row(session_id, root_session_id, resolution)


def _registry_row(
    session_id: str, root_session_id: str | None, resolution: session_registry.SessionResolution
) -> RegistryRow | None:
    info = resolution.resume_info or resolution.handoff_info
    shown = session_registry.ACTIVE_PHASES | session_registry.END_PHASES
    released = resolution.phase in session_registry.RELEASED_PHASES
    resumable = released and session_registry_state.resumable_after_release(resolution)
    if info is None or not (resolution.phase in shown or released and (resolution.interrupted_turns or resumable)):
        return None
    session: RegistryRow = {
        "session_id": session_id,
        "status": "running" if resolution.phase in session_registry.ACTIVE_PHASES else info.status,
        "result_available": False,
        "cwd": info.cwd,
        "engine": info.engine,
        "model": info.model,
        "effort": info.effort,
        "connection": session_registry.connection_label(info),
        "model_type": info.model_type,
        "launch_kind": info.launch_kind,
        **{key: value for key, value in info.launch_info.as_kwargs().items() if value is not None},
    }
    if info.started_at is not None:
        session["started_at"] = info.started_at
    if resumable:
        session["last_action"] = RELEASED_ACTION
        session["released"] = {
            "reason": resolution.released_reason,
            "at": display_time.local_iso(resolution.released_at) if resolution.released_at else None,
            "next_action": RELEASED_NEXT_ACTION,
        }
    error = result_projection.resolution_interruption_error(resolution)
    if resolution.phase is session_registry.Phase.INFERRED_END and not status_reader.owner_processes_exited(
        session_id, resolution
    ):
        session["status"] = "running"
    elif error is not None:
        session["error"] = error
    elif resolution.phase not in session_registry.ACTIVE_PHASES:
        recorded = result_projection.recorded_error_field(info.status, info.launch_info.terminal_error)
        if "error" in recorded:
            session["error"] = recorded["error"]
    diagnosis = owner_lost.diagnose(session_id, resolution, own_root_session_id=root_session_id)
    if diagnosis is not None:
        session.update(**diagnosis.diagnostics(), next_action=owner_lost.OWNER_LOST_NEXT_ACTION)
    return session
