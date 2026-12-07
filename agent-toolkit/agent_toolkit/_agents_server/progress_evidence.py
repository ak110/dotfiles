"""通常の点検に使うWIの所属と実行担当を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
from collections.abc import Callable, Mapping
from functools import cache, partial
from typing import TYPE_CHECKING

from agent_toolkit._agents_server import delegation_ownership, progress_evidence_lifecycle
from agent_toolkit._agents_server.progress_evidence_lifecycle import (
    OID,
    read_deferred_observations,
    read_evidence,
    read_owned_evidence,
    read_receipt,
    read_review,
    record_publication,
    terminal_handoff,
)
from agent_toolkit._agents_server.progress_history import (
    checked,
    progress_coverage,
    read_timestamp,
)
from agent_toolkit._common import task_documents
from agent_toolkit._common.wi_layout import DATED_NAME

if TYPE_CHECKING:
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot
    from agent_toolkit._common.session_registry import ResumeInfo

_START_LINE = re.compile(r"^(\S+) (着手待ち|実着手|実再開): (\S+)$")
_MENTIONED_WI = re.compile(rf"(?<![\w.-]){DATED_NAME.pattern}(?![\w.-])")

type RepositoryIdentity = tuple[pathlib.Path, pathlib.Path, str]
type SelectionReader = Callable[[pathlib.Path, str], object]


@dataclasses.dataclass(frozen=True)
class LaneEvidence:
    label: str
    pending: frozenset[str]
    processed: frozenset[str]
    integrated: bool | None = None
    initial_head: str | None = None


@dataclasses.dataclass
class Assignments:
    wis: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    targets: set[str] = dataclasses.field(default_factory=set)
    ended_wis: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    failed_wis: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    selection: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    integrated_marks: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    integrations: dict[tuple[str, str], tuple[str, str]] = dataclasses.field(default_factory=dict)
    integration_times: dict[tuple[str, str], float] = dataclasses.field(default_factory=dict)
    selected_by: dict[tuple[str, str], float] = dataclasses.field(default_factory=dict)
    observation_only: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    uncertain: set[str] = dataclasses.field(default_factory=set)
    started: dict[tuple[str, str], tuple[float, bool]] = dataclasses.field(default_factory=dict)
    complete: bool = False
    unassigned_sessions: int = 0
    terminal_sessions: set[str] = dataclasses.field(default_factory=set)
    plan_missing: bool = False
    live_sessions: frozenset[str] | None = None
    receipts: set[tuple[str, str, str]] = dataclasses.field(default_factory=set)
    last_activity: dict[str, str] = dataclasses.field(default_factory=dict)
    session_rows: dict[str, dict] = dataclasses.field(default_factory=dict)
    lane_pending: dict[tuple[str, str], set[str]] = dataclasses.field(default_factory=dict)
    lane_worktrees: dict[tuple[str, str], pathlib.Path] = dataclasses.field(default_factory=dict)
    lane_records: dict[tuple[str, str], LaneEvidence] = dataclasses.field(default_factory=dict)
    writes: dict[tuple[str, str], frozenset[str]] = dataclasses.field(default_factory=dict)
    executor_pids: set[int] = dataclasses.field(default_factory=set)
    handoffs: dict[str, str | None] = dataclasses.field(default_factory=dict)
    review_failures: dict[tuple[str, int], float] = dataclasses.field(default_factory=dict)
    review_history_missing: bool = False
    latest_review: dict[pathlib.Path, tuple[float, str, str | None]] = dataclasses.field(default_factory=dict)
    lane_verification: dict[tuple[str, str], tuple[pathlib.Path, str, str]] = dataclasses.field(default_factory=dict)
    pending_handoffs: dict[tuple[str, str], str] = dataclasses.field(default_factory=dict)
    publication_results: dict[pathlib.Path, tuple[float, str | None, str | None]] = dataclasses.field(default_factory=dict)
    priority_publication: dict[tuple[str, str, str], tuple[float, str, str]] = dataclasses.field(default_factory=dict)
    retired_priority_integrations: dict[tuple[str, str, str], tuple[str, float]] = dataclasses.field(default_factory=dict)
    selections: set[pathlib.Path] = dataclasses.field(default_factory=set)

    def for_wi(self, target: str, name: str) -> bool | None:
        if (target, name) in self.wis:
            return True
        if self.complete and target not in self.uncertain:
            return False
        return None


def _selection_document(root: pathlib.Path, path: str) -> object:
    import yaml  # pylint: disable=import-outside-toplevel

    try:
        return yaml.safe_load(read_owned_evidence(root, path))
    except OSError, ValueError, yaml.YAMLError:
        return None


def priority_selections(path: pathlib.Path) -> list[tuple[str, str, str, str, str | None, str | None]] | None:
    from agent_toolkit._plan import selection as wi_selection  # pylint: disable=import-outside-toplevel

    rows = wi_selection.decisions(_selection_document(path.parent, str(path)))
    if rows is None:
        return None
    selected = []
    for row in rows:
        if not isinstance(row, dict) or wi_selection.PRIORITY_PUBLICATION_KEY not in row:
            continue
        priority = wi_selection.priority_target(row[wi_selection.PRIORITY_PUBLICATION_KEY])
        if priority is None:
            return None
        repo, branch, head, check = priority
        name, lane = row.get(wi_selection.WI_KEY), row.get(wi_selection.LANE_KEY)
        if (
            not isinstance(name, str)
            or not DATED_NAME.fullmatch(name)
            or not isinstance(lane, str)
            or not wi_selection.LANE_ID.fullmatch(lane)
        ):
            return None
        selected.append((repo, branch, name, lane, head, check))
    return selected


@dataclasses.dataclass(frozen=True)
class _LaneSelection:
    common_dir: pathlib.Path
    pending: frozenset[str]
    observations: frozenset[str]
    integrated: frozenset[str]
    selected_by: dict[str, float]
    integrated_at: dict[str, tuple[str, str, str | None]]
    verification: tuple[str, str] | None
    writes: dict[str, frozenset[str]] = dataclasses.field(default_factory=dict)
    integrated_lane: bool | None = None
    initial_head: str | None = None


def _verification_failure(record: dict, root: pathlib.Path) -> tuple[str, str] | None:
    state = record.get("integration")
    if not isinstance(state, dict) or state.get("phase") != "verified":
        return None
    head, runs = state.get("new_head"), state.get("results")
    unknown = "統合検証の結果未確認"
    if not isinstance(head, str) or not OID.fullmatch(head):
        return "", unknown
    if not isinstance(runs, dict):
        return head, unknown
    verification = [run for label, run in runs.items() if label.startswith("verification-")]
    missing = not verification
    for run in verification:
        status = run.get("wrapper_exit_code") if isinstance(run, dict) else None
        if not isinstance(status, int) or isinstance(status, bool):
            missing = True
            continue
        body = checked(partial(read_owned_evidence, root, run.get("record_path")), "")
        result = checked(partial(json.loads, body), None)
        if not isinstance(result, dict) or result.get("git_head") != head or result.get("wrapper_exit_code") != status:
            missing = True
        elif status:
            return head, "統合検証が時間切れ" if result.get("timed_out") else "統合検証が失敗"
    return (head, unknown) if missing else None


def _current_lane(
    info: ResumeInfo, inputs: dict[str, str], root: pathlib.Path, selection_document: SelectionReader
) -> _LaneSelection | None:
    from agent_toolkit._atk import lane_integration_input, lane_records  # pylint: disable=import-outside-toplevel
    from agent_toolkit._plan import selection as wi_selection  # pylint: disable=import-outside-toplevel

    lane = inputs.get("レーン識別子", "")
    path = pathlib.Path(inputs.get("所有登録", ""))
    if (
        inputs.get("担当種別") != "レーン担当"
        or not lane_records.LANE.fullmatch(lane)
        or not path.is_absolute()
        or path.parent.parent != lane_records.lanes_root()
        or path.name != f"{lane}.json"
    ):
        return None
    record = json.loads(read_evidence(path))
    if (
        record["lane"] != lane
        or record["base_branch"] != inputs.get("統合先branch")
        or record.get("selection_file") != inputs.get("選定結果の出力先ファイル")
        or pathlib.Path(record["worktree"]).resolve() != pathlib.Path(info.cwd).resolve()
    ):
        return None
    saved = {"lane_wis": record.get("wis", []), "processed_wis": record.get("processed_wis", [])}
    document = selection_document(root, record["selection_file"]) if record.get("selection_file") else None
    decisions = wi_selection.decisions(document)
    if decisions is not None:
        saved = lane_records.selection_snapshot(document, lane)
    selected, finished = saved["lane_wis"], saved["processed_wis"]
    if (
        not isinstance(selected, list)
        or not isinstance(finished, list)
        or not all(isinstance(name, str) and DATED_NAME.fullmatch(name) for name in [*selected, *finished])
    ):
        return None
    pending = frozenset(selected) - frozenset(finished)
    observation = frozenset(
        row[wi_selection.WI_KEY]
        for row in decisions or ()
        if isinstance(row, dict)
        and row.get(wi_selection.LANE_KEY) == lane
        and isinstance(row.get(wi_selection.WI_KEY), str)
        and DATED_NAME.fullmatch(row[wi_selection.WI_KEY])
        and str(row.get("再開位置", "")).startswith("反映後の観測だけが残る")
    )
    writes = {
        row[wi_selection.WI_KEY]: frozenset(paths)
        for row in decisions or ()
        if isinstance(row, dict)
        and isinstance(row.get(wi_selection.WI_KEY), str)
        and isinstance(paths := row.get("書込対象"), list)
        and all(isinstance(item, str) for item in paths)
    }
    integrated = frozenset(finished) if decisions is not None else frozenset()
    raw_start = record.get("lane_started_at", inputs.get("レーン開始時刻"))
    lane_start = checked(partial(read_timestamp, raw_start, float("inf")), None)
    initial_names = _initial_lane_wis(document, decisions, lane)
    selected_by = {name: lane_start for name in (pending | integrated) & initial_names} if lane_start is not None else {}
    integrated_at: dict[str, tuple[str, str, str | None]] = {}
    integration = record.get("integration")
    identity = integration.get("input") if isinstance(integration, dict) else None
    if (
        isinstance(integration, dict)
        and integration.get("phase") == "finalized"
        and isinstance(identity, dict)
        and identity.get("no_merge") is False
        and isinstance(manifest := identity.get("manifest"), dict)
        and isinstance(head := integration.get("integrated_head"), str)
        and OID.fullmatch(head)
        and isinstance(branch := record.get("base_branch"), str)
        and branch
    ):
        processed: list[str] = checked(partial(lane_integration_input.processed_wis, manifest), [])
        integrated_at = {
            name: (head, branch, integration.get("finalization_values", {}).get("completed_at"))
            for name in processed
            if name in integrated
        }
    return _LaneSelection(
        pathlib.Path(record["common_dir"]).resolve(),
        pending,
        observation,
        integrated,
        selected_by,
        integrated_at,
        _verification_failure(record, path.with_name(f"{lane}-integration")),
        writes,
        saved.get("integrated") if isinstance(saved.get("integrated"), bool) else None,
        record.get("initial_head") if isinstance(record.get("initial_head"), str) else None,
    )


def _initial_lane_wis(document: object, decisions: list[object] | None, lane: str) -> set[str]:
    from agent_toolkit._plan import selection as wi_selection  # pylint: disable=import-outside-toplevel

    if not isinstance(document, dict):
        return set()
    if wi_selection.compact_lane_candidate_count(document) is not None:
        added = document.get(wi_selection.ADDED_WIS_KEY, [])
        if not isinstance(added, list):
            return set()
        return {
            name
            for row in decisions or ()
            if isinstance(row, dict)
            and isinstance(name := row.get(wi_selection.WI_KEY), str)
            and name not in added
            and not row.get(wi_selection.TRANSFERRED_FROM_KEY)
        }
    initial = document.get(wi_selection.INITIAL_ALLOCATION_KEY)
    members = initial.get("レーン割当") if isinstance(initial, dict) else None
    if not isinstance(members, dict):
        return set()
    return {name for name, assigned in members.items() if isinstance(name, str) and assigned == lane}


def _starts(
    root: pathlib.Path, inputs: dict, pending: frozenset[str], now: float, *, integrated: frozenset[str]
) -> tuple[dict[str, tuple[float, bool]], dict[str, float]]:
    events: dict[str, tuple[float, bool]] = {}
    selected: dict[str, float] = {}
    lines = read_owned_evidence(root, inputs.get("引き継ぎ記録先")).splitlines()
    for line in lines:
        match = _START_LINE.fullmatch(line)
        if match:
            time, event, names = match.groups()
            stamp = checked(partial(read_timestamp, time, now), None)
            if stamp is None:
                continue
            for name in names.split(","):
                previous = events.get(name)
                started = event != "着手待ち"
                if (
                    name in pending
                    and (name not in integrated or event != "実着手")
                    and (previous is None or stamp >= previous[0])
                ):
                    events[name] = (stamp, started)
                if name in pending and not started:
                    selected[name] = max(stamp, selected.get(name, stamp))
    return events, selected


def _role(info: ResumeInfo) -> str | None:
    if info.launch_info.task_role:
        return info.launch_info.task_role.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    path = task_documents.launched_task_document(info.launch_info.prompt)
    return path.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) if path else None


def assignments(
    session_id: str, snapshot: ProgressWiSnapshot, state: dict, now: float, *, environment: Mapping[str, str] | None = None
) -> Assignments:
    from agent_toolkit._atk import managed_temp  # pylint: disable=import-outside-toplevel

    result = Assignments()
    tracked = state.get("agents_server_sessions", {})
    root = managed_temp.find_session_temp(session_id)
    if not isinstance(tracked, dict) or len(tracked) > 256 or root is None:
        return result
    if environment is None:
        owner, live = progress_coverage(session_id, activity=result.last_activity)
    else:
        owner, live = progress_coverage(
            session_id, activity=result.last_activity, sessions=result.session_rows, environment=environment
        )
    result.complete = live is not None
    result.live_sessions = frozenset(live) if live is not None else None
    owned = owner or session_id
    by_wi: dict[str, list[RepositoryIdentity]] = {}
    for scope in snapshot.repositories:
        identity = scope.repository.worktree.resolve(), scope.repository.common_dir.resolve(), scope.repository.key
        for entry in scope.entries:
            by_wi.setdefault(entry[0].name, []).append(identity)

    missing_plans: tuple[dict[pathlib.Path, set[str]], bool] = ({}, True)
    plans, result.plan_missing = checked(partial(_owned_plan_wis, owned), missing_plans) if live else ({}, False)
    result.complete = result.complete and not result.plan_missing
    target_keys = tuple((scope.repository.common_dir.resolve(), scope.repository.key) for scope in snapshot.repositories)
    assign = _AssignmentScan(result, owned, live, by_wi, now, cache(_selection_document), plans, target_keys)
    grants = {grant.session_id: grant for grant in delegation_ownership.children(session_id)}
    outgoing = {grant.session_id for grant in delegation_ownership.physical_children(session_id) if grant.owner != session_id}
    covered_records = tracked.keys() - outgoing - grants.keys()
    for session in covered_records:
        _assigned_session(assign, session, tracked[session], root)
    old_records: dict[str, dict] = {}
    for session, grant in grants.items():
        if grant.physical_parent not in old_records:
            old_records[grant.physical_parent] = _tracked_sessions(grant.physical_parent)
        _assigned_session(
            assign, session, old_records[grant.physical_parent].get(session), root, physical_root=grant.source_root
        )
    if live is not None:
        covered = _lane_reviews(assign, {session for _, session in result.lane_worktrees})
        if live.keys() - covered_records - grants.keys() - covered:
            result.complete = False
    return result


def _owned_plan_wis(owner: str) -> tuple[dict[pathlib.Path, set[str]], bool]:
    from agent_toolkit._plan import locations, owner_records, structure  # pylint: disable=import-outside-toplevel

    plans: dict[pathlib.Path, set[str]] = {}
    missing = False
    root = locations.working_plans_root()
    for record in root.rglob("*.owner.json"):
        main = record.with_name(record.name.removesuffix(".owner.json") + ".md")
        if record.is_symlink() or owner_records.read_owner_session_id(main) != owner:
            continue
        body = checked(partial(read_owned_evidence, root, str(main)), None)
        metadata, errors = structure.parse_plan_metadata(body) if body is not None else (None, [])
        if metadata is None or errors:
            missing = True
            continue
        target = pathlib.Path(metadata.values.get("対象リポジトリ", ""))
        if target.is_absolute():
            plans.setdefault(target.resolve(), set()).update(name for name, _ in metadata.related_wi)
    return plans, missing


def _tracked_sessions(session: str) -> dict:
    from agent_toolkit._common import session_state  # pylint: disable=import-outside-toplevel

    records = session_state.read_state(session).get("agents_server_sessions")
    return records if isinstance(records, dict) and len(records) <= 256 else {}


@dataclasses.dataclass(frozen=True)
class _AssignmentScan:
    result: Assignments
    owner: str
    live: dict[str, str | None] | None
    by_wi: dict[str, list[RepositoryIdentity]]
    now: float
    selection_document: SelectionReader
    plans: dict[pathlib.Path, set[str]] = dataclasses.field(default_factory=dict)
    target_keys: tuple[tuple[pathlib.Path, str], ...] = ()


def _lane_reviews(scan: _AssignmentScan, lanes: set[str]) -> set[str]:
    from agent_toolkit._common import session_registry  # pylint: disable=import-outside-toplevel

    assert scan.live is not None
    covered = set()
    for lane in sorted(lanes):
        children = _tracked_sessions(lane)
        for session, record in children.items():
            if not isinstance(record, dict) or record.get("owner_agent_id") != "main":
                continue
            if scan.live.get(session) == lane:
                covered.add(session)
            if record.get("model_type") != "review" or record.get("kill_requested"):
                continue
            current = checked(partial(session_registry.resolve, session), None)
            if current is None or current.owner_root_session_id != scan.owner or current.resume_pending:
                continue
            info = current.resume_info or current.handoff_info
            if info is None or _role(info) != "exec-review":
                continue
            active = scan.live.get(session) == lane
            if active or (current.state is session_registry.Resolution.TERMINAL and not current.inferred_terminal):
                inputs = checked(partial(task_documents.task_prompt_inputs, info.launch_info.prompt), None)
                if inputs is not None:
                    read_review(scan.result, session, info, inputs, active, scan.now)
                elif active:
                    scan.result.unassigned_sessions += 1
    return covered


def _assign_freeform(scan: _AssignmentScan, info: ResumeInfo) -> None:
    names = set(_MENTIONED_WI.findall(info.launch_info.prompt))
    cwd = pathlib.Path(info.cwd)
    if names and cwd.is_absolute() and (directory := progress_evidence_lifecycle.publication_common(cwd)) is not None:
        keys = {key for common, key in scan.target_keys if common == directory}
        if len(keys) == 1:
            key = next(iter(keys))
            scan.result.wis.update((key, name) for name in names)
            return
    scan.result.unassigned_sessions += 1


def _retired_priority_lane(scan: _AssignmentScan, info: ResumeInfo, inputs: dict[str, str], selection: pathlib.Path) -> None:
    if inputs.get("担当種別") != "レーン担当" or info.status != "completed" or not info.launch_info.final_responses:
        return
    turn, body = info.launch_info.final_responses[-1]
    if turn != info.turn_seq:
        return
    picked = priority_selections(selection)
    lane_label = inputs.get("レーン識別子")
    belonging = [(branch, name) for _, branch, name, lane, _, _ in picked or () if lane == lane_label]
    cwd = pathlib.Path(inputs.get("統合先worktree", ""))
    stamp = checked(partial(read_timestamp, info.session_updated_at, scan.now), None)
    if not belonging or not cwd.is_absolute() or stamp is None:
        return
    common = progress_evidence_lifecycle.publication_common(cwd)
    receipt = checked(partial(progress_evidence_lifecycle.integrated_receipt, body.splitlines(), cwd), None)
    if common is None or receipt is None:
        return
    head, names = receipt
    for branch, name in belonging:
        if name not in names:
            continue
        keys = {key for _, directory, key in scan.by_wi.get(name, ()) if directory == common}
        if len(keys) != 1:
            continue
        identity = next(iter(keys)), branch, name
        observed = scan.result.retired_priority_integrations.get(identity)
        if observed is None or stamp >= observed[1]:
            scan.result.retired_priority_integrations[identity] = head, stamp


def _assigned_session(
    scan: _AssignmentScan, session: str, record: object, root: pathlib.Path, *, physical_root: str | None = None
) -> None:
    from agent_toolkit._common import session_registry  # pylint: disable=import-outside-toplevel

    result, live = scan.result, scan.live

    def uncertain() -> None:
        result.complete = False

    if not isinstance(record, dict) or record.get("owner_agent_id") != "main":
        if physical_root is not None or (live is not None and session in live):
            uncertain()
        return
    current = checked(partial(session_registry.resolve, session), None)
    if current is None or current.owner_root_session_id != (physical_root or scan.owner):
        uncertain()
        return
    terminal = (
        current.state is session_registry.Resolution.TERMINAL and not current.inferred_terminal and not current.resume_pending
    )
    active = (
        current.state is session_registry.Resolution.RUNNING and not current.resume_pending and bool(current.live_executors)
    )
    if (
        (live is not None and ((session in live) != active))
        or (not active and not terminal)
        or (active and record.get("kill_requested"))
    ):
        uncertain()
        return
    if terminal:
        result.terminal_sessions.add(session)
    if active:
        result.executor_pids.update(process.pid for process in current.live_executors)
    info = current.resume_info or current.handoff_info
    if info is None:
        if active:
            uncertain()
        return
    if "\n## 前任からの引き継ぎ\n" in info.launch_info.prompt:
        result.handoffs[session] = info.launch_info.created_at
    role = _role(info)
    if role is None:
        if active:
            _assign_freeform(scan, info)
        return
    inputs = checked(partial(task_documents.task_prompt_inputs, info.launch_info.prompt), None)
    if inputs is None:
        if active:
            result.unassigned_sessions += 1
        return
    # 旧名は改名前に起動した公開担当の記録を読むために受ける。  # pyfltr: allow-comment
    if role in {"publication", "session-termination"}:
        record_publication(result, info, terminal, scan.now)
        if terminal:
            read_deferred_observations(result, info, inputs, scan.by_wi)
        return
    if role == "exec-review":
        read_review(result, session, info, inputs, active, scan.now)
        return
    if (terminal and role != "exec") or role in {
        "wi-draft-review",
        "similar-review",
        "reader-fit-review",
        "usability-review",
    }:
        return
    if role != "exec":
        uncertain()
        return
    selection = pathlib.Path(inputs.get("選定結果の出力先ファイル", ""))
    owned_selection = selection.is_absolute() and selection.resolve().is_relative_to(root.resolve())
    lane = checked(partial(_current_lane, info, inputs, root, scan.selection_document), None)
    if lane is None:
        if terminal and owned_selection:
            result.selections.add(selection)
            _retired_priority_lane(scan, info, inputs, selection)
        if active:
            uncertain()
        return
    if owned_selection:
        result.selections.add(selection)
    observations, integrated = lane.observations, lane.integrated
    planned = scan.plans.get(pathlib.Path(info.cwd).resolve(), set()) if active else set()
    pending = lane.pending | (planned - integrated)
    names = pending | observations | integrated
    handoff = terminal_handoff(scan.owner, session, info, scan.now) if terminal and pending else None
    received = read_receipt(record, session, current, root, names)
    missing_starts: tuple[dict[str, tuple[float, bool]], dict[str, float]] = ({}, {})
    starts, selected_by = checked(partial(_starts, root, inputs, names, scan.now, integrated=integrated), missing_starts)
    selected_by.update(lane.selected_by)
    lane_targets = {key for common, key in scan.target_keys if common == lane.common_dir}
    if active and len(lane_targets) == 1:
        key = next(iter(lane_targets))
        result.lane_worktrees[(key, session)] = pathlib.Path(info.cwd)
        result.lane_pending.setdefault((key, session), set())
        if lane.verification is not None:
            result.lane_verification[(key, session)] = (pathlib.Path(info.cwd), *lane.verification)
    for target in lane_targets:
        if (label := inputs.get("レーン識別子")) is None:
            continue
        target_names = (
            names
            if len(lane_targets) == 1
            else frozenset(name for name in names if any(key == target for _, _, key in scan.by_wi.get(name, ())))
        )
        if target_names or len(lane_targets) == 1:
            result.lane_records[(target, session)] = LaneEvidence(
                label, pending & target_names, integrated & target_names, lane.integrated_lane, lane.initial_head
            )
    for name, paths in lane.writes.items():
        for _, common, key in scan.by_wi.get(name, ()):
            identity = key, name
            if common == lane.common_dir:
                if active:
                    result.writes[identity] = paths
                else:
                    result.writes.setdefault(identity, paths)
    for name in names:
        restarted = name in integrated and name in starts and starts[name][1]
        keys = [key for _, directory, key in scan.by_wi.get(name, ()) if directory == lane.common_dir]
        if len(keys) != 1:
            if active and name in pending:
                uncertain()
            continue
        key = keys[0]
        identity = (key, name)
        if active:
            result.lane_worktrees[(key, session)] = pathlib.Path(info.cwd)
            remaining = result.lane_pending.setdefault((key, session), set())
            if name in pending:
                remaining.add(name)
            if lane.verification is not None:
                result.lane_verification[(key, session)] = (pathlib.Path(info.cwd), *lane.verification)
        if name in integrated:
            result.integrated_marks.add(identity)
            if name in lane.integrated_at:
                head, branch, completed_at = lane.integrated_at[name]
                result.integrations[identity] = head, branch
                if (integration_time := checked(partial(read_timestamp, completed_at, scan.now), None)) is not None:
                    result.integration_times[identity] = integration_time
        if (selected_at := selected_by.get(name)) is not None and selected_at <= scan.now:
            result.selected_by[identity] = min(selected_at, result.selected_by.get(identity, selected_at))
        if name in observations:
            result.observation_only.add(identity)
        if name in pending and active:
            result.selection.add(identity)
        if name in received and (name not in integrated or name in observations or restarted or not active):
            if active:
                result.wis.add(identity)
                result.receipts.add((session, key, name))
                result.targets.add(key)
            elif terminal:
                result.ended_wis.add(identity)
                if handoff is not None and name in pending:
                    result.pending_handoffs[identity] = handoff
                if info.status in {"failed", "interrupted"}:
                    result.failed_wis.add(identity)
        elif active and name in pending:
            result.uncertain.add(key)
        if name in starts:
            previous = result.started.get(identity)
            if previous is None or previous < starts[name]:
                result.started[identity] = starts[name]
    return
