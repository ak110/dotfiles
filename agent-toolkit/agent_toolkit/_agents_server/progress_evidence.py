"""通常の点検に使うWIの所属と実行担当を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import sqlite3
from collections.abc import Callable, Mapping
from functools import partial
from typing import TYPE_CHECKING

from agent_toolkit._agents_server import (
    delegation_ownership,
    progress_agents,
    progress_evidence_lifecycle,
    retained_results,
)
from agent_toolkit._agents_server.progress_agents import RunnerAgent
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

_MENTIONED_WI = re.compile(rf"(?<![\w.-]){DATED_NAME.pattern}(?![\w.-])")

type RepositoryIdentity = tuple[pathlib.Path, pathlib.Path, str]


@dataclasses.dataclass(frozen=True)
class LaneEvidence:
    label: str
    pending: frozenset[str]
    initial_head: str | None = None


@dataclasses.dataclass
class Assignments:
    wis: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    targets: set[str] = dataclasses.field(default_factory=set)
    failed_wis: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    selection: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    observation_only: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    uncertain: set[str] = dataclasses.field(default_factory=set)
    started: dict[tuple[str, str], tuple[float, bool]] = dataclasses.field(default_factory=dict)
    complete: bool = False
    missing: str = "委譲した担当の一部を、受領記録と照合できない"
    """`complete`でない理由。  pyfltr: allow-comment"""
    terminal_sessions: set[str] = dataclasses.field(default_factory=set)
    live_sessions: frozenset[str] | None = None
    receipts: set[tuple[str, str, str]] = dataclasses.field(default_factory=set)
    last_activity: dict[str, str] = dataclasses.field(default_factory=dict)
    session_rows: dict[str, dict] = dataclasses.field(default_factory=dict)
    lane_pending: dict[tuple[str, str], set[str]] = dataclasses.field(default_factory=dict)
    lane_worktrees: dict[tuple[str, str], pathlib.Path] = dataclasses.field(default_factory=dict)
    lane_records: dict[tuple[str, str], LaneEvidence] = dataclasses.field(default_factory=dict)
    executor_pids: set[int] = dataclasses.field(default_factory=set)
    latest_review: dict[pathlib.Path, tuple[float, str, str | None, str | None]] = dataclasses.field(default_factory=dict)
    """レビューした場所ごとの、時刻・対象HEAD・問題・頼んだレーンの担当。  pyfltr: allow-comment"""
    lane_verification: dict[tuple[str, str], tuple[pathlib.Path, str, str]] = dataclasses.field(default_factory=dict)
    pending_handoffs: dict[tuple[str, str], str] = dataclasses.field(default_factory=dict)
    publication_results: dict[pathlib.Path, tuple[float, str | None, str | None]] = dataclasses.field(default_factory=dict)

    def for_wi(self, target: str, name: str) -> bool | None:
        if (target, name) in self.wis:
            return True
        if self.complete and target not in self.uncertain:
            return False
        return None


@dataclasses.dataclass(frozen=True)
class _LaneAssignment:
    label: str
    common_dir: pathlib.Path
    pending: frozenset[str]
    verification: tuple[str, str] | None
    initial_head: str | None = None
    allocated_at: str | None = None
    begun: bool = False
    """割り当てたWIのどれかを処理し終えた。  pyfltr: allow-comment"""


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


def _current_lane(info: ResumeInfo, inputs: dict[str, str]) -> _LaneAssignment | None:
    from agent_toolkit._atk import lane_records

    path = pathlib.Path(inputs.get("所有登録", ""))
    lane = path.stem
    if (
        not lane_records.LANE.fullmatch(lane)
        or not path.is_absolute()
        or path.parent.parent != lane_records.lanes_root()
        or path.suffix != ".json"
    ):
        return None
    record = json.loads(read_evidence(path))
    if (
        record["lane"] != lane
        or record["base_branch"] != inputs.get("統合先branch")
        or pathlib.Path(record["worktree"]).resolve() != pathlib.Path(info.cwd).resolve()
    ):
        return None
    selected, finished = record.get("wis", []), record.get("processed_wis", [])
    if (
        not isinstance(selected, list)
        or not isinstance(finished, list)
        or not all(isinstance(name, str) and DATED_NAME.fullmatch(name) for name in [*selected, *finished])
    ):
        return None
    return _LaneAssignment(
        lane_records.display_lane(record),
        pathlib.Path(record["common_dir"]).resolve(),
        frozenset(selected) - frozenset(finished),
        _verification_failure(record, path.with_name(f"{lane}-integration")),
        record.get("initial_head") if isinstance(record.get("initial_head"), str) else None,
        record.get("lane_started_at"),
        bool(finished),
    )


def _ended_before_allocation(info: ResumeInfo, lane: _LaneAssignment, now: float) -> bool:
    """同じ番号のレーンを使い回す前の割り当てで終わった担当かを返す。  pyfltr: allow-comment"""
    ended, allocated = (
        checked(partial(read_timestamp, value, now), None) for value in (info.session_updated_at, lane.allocated_at)
    )
    return ended is not None and allocated is not None and ended < allocated


def _role(info: ResumeInfo) -> str | None:
    if info.launch_info.task_role:
        return info.launch_info.task_role.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    path = task_documents.launched_task_document(info.launch_info.prompt)
    return path.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) if path else None


def assignments(
    session_id: str | None,
    snapshot: ProgressWiSnapshot,
    state: dict,
    now: float,
    *,
    environment: Mapping[str, str] | None = None,
) -> Assignments:
    """担当の割り当てを読む。`session_id`は管理サービスの担当を持つ会話で、runnerの担当は会話によらず全て読む。

    pyfltr: allow-comment
    """
    from agent_toolkit._atk import managed_temp
    from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING

    result = Assignments()
    tracked = state.get("agents_server_sessions", {})
    root = managed_temp.find_session_temp(session_id) if session_id else None
    if not isinstance(tracked, dict) or len(tracked) > 256 or (tracked and root is None):
        result.missing = "会話の委譲の記録か一時領域を読めない"
        return result
    if session_id is None:
        owner, live = None, None
    elif environment is None:
        owner, live = progress_coverage(session_id, activity=result.last_activity)
    else:
        owner, live = progress_coverage(
            session_id, activity=result.last_activity, sessions=result.session_rows, environment=environment
        )
    result.complete = live is not None
    if live is None:
        result.missing = "担当の稼働の記録を読めない" if session_id else "オーケストレーターの会話を1つに決められない"
    if live is None and not _managed_workers():
        # 管理サービスの担当が全て終わっていれば、読めない投影や終わった担当の記録は判定を妨げない。  # pyfltr: allow-comment
        live = {}
        result.complete = settled = True
    else:
        settled = False
    agents: list[RunnerAgent] = []
    unread = None
    try:
        agents = progress_agents.read()
    except (OSError, ValueError, sqlite3.Error) as error:
        unread = f"担当のDBを読めない（{type(error).__name__}）"
    running = {agent.session for agent in agents if agent.active}
    result.live_sessions = frozenset(live.keys() | running) if live is not None else None
    by_wi: dict[str, list[RepositoryIdentity]] = {}
    processing: set[tuple[str, str]] = set()
    for scope in snapshot.repositories:
        identity = scope.repository.worktree.resolve(), scope.repository.common_dir.resolve(), scope.repository.key
        for entry in scope.entries:
            by_wi.setdefault(entry[0].name, []).append(identity)
            if entry[3] == WI_STATE_PROCESSING:
                processing.add((scope.repository.key, entry[0].name))

    target_keys = tuple((scope.repository.common_dir.resolve(), scope.repository.key) for scope in snapshot.repositories)
    assign = _AssignmentScan(result, owner or session_id or "", live, by_wi, now, target_keys, processing)
    grants = {grant.session_id: grant for grant in delegation_ownership.children(session_id)} if session_id else {}
    physical = delegation_ownership.physical_children(session_id) if session_id else ()
    outgoing = {grant.session_id for grant in physical if grant.owner != session_id}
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
    result.complete |= settled
    _runner_agents(assign, agents)
    if unread is not None:
        result.complete, result.missing = False, unread
    return result


def _managed_workers() -> bool:
    """管理サービスで動く担当が残っているかを返す。  pyfltr: allow-comment"""
    from agent_toolkit._common import registry_index, session_registry

    for name, entry in registry_index.entries().items():
        if not entry.pending and not entry.claimed:
            continue
        phase = session_registry.resolve(name).phase
        if phase in session_registry.ACTIVE_PHASES or phase is session_registry.Phase.UNREADABLE:
            return True
    return False


def _tracked_sessions(session: str) -> dict:
    from agent_toolkit._common import session_state

    records = session_state.read_state(session).get("agents_server_sessions")
    return records if isinstance(records, dict) and len(records) <= 256 else {}


@dataclasses.dataclass(frozen=True)
class _AssignmentScan:
    result: Assignments
    owner: str
    live: dict[str, str | None] | None
    by_wi: dict[str, list[RepositoryIdentity]]
    now: float
    target_keys: tuple[tuple[pathlib.Path, str], ...] = ()
    processing: set[tuple[str, str]] = dataclasses.field(default_factory=set)


@dataclasses.dataclass(frozen=True)
class _Worker:
    """記録の置き場所によらず、判定に使う担当の事実。  pyfltr: allow-comment"""

    session: str
    info: ResumeInfo
    active: bool
    received: Callable[[frozenset[str]], frozenset[str]]
    """割り当てたWIのうち、担当が受け取ったもの。  pyfltr: allow-comment"""
    result_waiting: Callable[[], bool]
    conversation: str | None = None
    ancestors: tuple[str, ...] = ()
    """起動した担当から順にたどった先。  pyfltr: allow-comment"""


def _runner_agents(scan: _AssignmentScan, agents: list[RunnerAgent]) -> None:
    result = scan.result
    known = {agent.session: agent for agent in agents}
    occupied = {(_role(agent.info), agent.info.cwd) for agent in agents if agent.active and agent.info is not None}
    # レビューの結果を頼んだレーンへ結び付けるため、レーンの担当を先に読む。  # pyfltr: allow-comment
    for agent in sorted(agents, key=lambda agent: agent.info is not None and _role(agent.info) == "exec-review"):
        ancestors = _ancestors(agent, known)
        if agent.active:
            result.executor_pids.update(progress_agents.engine_processes(agent.engine))
            # 配下の担当が動いている間は、起動した担当も進んでいる。  # pyfltr: allow-comment
            for session in (agent.session, *ancestors):
                result.last_activity[session] = max(agent.activity, result.last_activity.get(session, ""))
        else:
            result.terminal_sessions.add(agent.session)
        if agent.active or agent.result_waiting:
            result.session_rows[agent.session] = agent.row
        if (info := agent.info) is None:
            continue
        # 同じ場所を後の担当が引き継いでいれば、終わったレーン担当の割り当ては残っていない。  # pyfltr: allow-comment
        if not agent.active and _role(info) == "exec" and ("exec", info.cwd) in occupied:
            continue
        _project(
            scan,
            _Worker(
                agent.session,
                info,
                agent.active,
                lambda pending, started=agent.conversation is not None: pending if started else frozenset(),
                lambda waiting=agent.result_waiting: waiting,
                agent.conversation,
                ancestors,
            ),
        )


def _ancestors(agent: RunnerAgent, known: Mapping[str, RunnerAgent]) -> tuple[str, ...]:
    found: list[str] = []
    while (parent := known.get(agent.row["parent_session_id"] or "")) is not None and parent.session not in found:
        found.append(parent.session)
        agent = parent
    return tuple(found)


def _lane_reviews(scan: _AssignmentScan, lanes: set[str]) -> set[str]:
    from agent_toolkit._common import session_registry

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
            if current is None or current.owner_root_session_id != scan.owner:
                continue
            if current.phase is session_registry.Phase.RESUMING:
                continue
            info = current.resume_info or current.handoff_info
            if info is None or _role(info) != "exec-review":
                continue
            active = scan.live.get(session) == lane
            if active or current.phase is session_registry.Phase.ENDED:
                inputs = checked(partial(task_documents.task_prompt_inputs, info.launch_info.prompt), None)
                if inputs is not None:
                    read_review(scan.result, session, info, inputs, active, scan.now)
    return covered


def _assign_freeform(scan: _AssignmentScan, info: ResumeInfo) -> None:
    names = set(_MENTIONED_WI.findall(info.launch_info.prompt))
    cwd = pathlib.Path(info.cwd)
    if names and cwd.is_absolute() and (directory := progress_evidence_lifecycle.publication_common(cwd)) is not None:
        keys = {key for common, key in scan.target_keys if common == directory}
        if len(keys) == 1:
            key = next(iter(keys))
            scan.result.wis.update((key, name) for name in names)


def _assigned_session(
    scan: _AssignmentScan, session: str, record: object, root: pathlib.Path | None, *, physical_root: str | None = None
) -> None:
    from agent_toolkit._common import session_registry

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
    terminal = current.phase is session_registry.Phase.ENDED
    active = current.phase is session_registry.Phase.RUNNING and bool(current.live_executors)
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
    _project(
        scan,
        _Worker(
            session,
            info,
            active,
            partial(read_receipt, record, session, current, root),
            lambda: retained_results.read_retained_result(scan.owner, session, expected_turn_seq=info.turn_seq) is not None,
        ),
    )


def _project(scan: _AssignmentScan, worker: _Worker) -> None:
    result, session, info, active = scan.result, worker.session, worker.info, worker.active
    terminal = not active
    role = _role(info)
    if role is None:
        if active:
            _assign_freeform(scan, info)
        return
    inputs = checked(partial(task_documents.task_prompt_inputs, info.launch_info.prompt), None)
    if inputs is None:
        return
    # 旧名は改名前に起動した公開担当の記録を読むために受ける。  # pyfltr: allow-comment
    if role in {"publication", "session-termination"}:
        record_publication(result, info, terminal, scan.now)
        if terminal:
            read_deferred_observations(result, info, inputs, scan.by_wi)
        return
    if role == "exec-review":
        read_review(
            result,
            session,
            info,
            inputs,
            active,
            scan.now,
            conversation=worker.conversation,
            lane=next((name for name in worker.ancestors if any(name == lane for _, lane in result.lane_worktrees)), None),
        )
        return
    # ほかの役割は、割り当てのWIを処理しない。  # pyfltr: allow-comment
    if role != "exec" or inputs.get("担当種別") != "レーン担当":
        return
    lane = checked(partial(_current_lane, info, inputs), None)
    if lane is None:
        if active:
            result.complete = False
        return
    if terminal and _ended_before_allocation(info, lane, scan.now):
        return
    pending = lane.pending
    handoff = terminal_handoff(worker.result_waiting, info, scan.now) if terminal and pending else None
    received = worker.received(pending)
    launched = max(
        (
            stamp
            for value in (info.launch_info.created_at, lane.allocated_at)
            if (stamp := checked(partial(read_timestamp, value, scan.now), None)) is not None
        ),
        default=None,
    )
    # 1件でも着手していれば、残りは順番を待っている。  # pyfltr: allow-comment
    begun = lane.begun or any((key, name) in scan.processing for _, key in scan.target_keys for name in pending)
    lane_targets = {key for common, key in scan.target_keys if common == lane.common_dir}
    if active and len(lane_targets) == 1:
        key = next(iter(lane_targets))
        result.lane_worktrees[(key, session)] = pathlib.Path(info.cwd)
        result.lane_pending.setdefault((key, session), set())
        if lane.verification is not None:
            result.lane_verification[(key, session)] = (pathlib.Path(info.cwd), *lane.verification)
    for target in lane_targets:
        target_names = (
            pending
            if len(lane_targets) == 1
            else frozenset(name for name in pending if any(key == target for _, _, key in scan.by_wi.get(name, ())))
        )
        if target_names or len(lane_targets) == 1:
            result.lane_records[(target, session)] = LaneEvidence(lane.label, target_names, lane.initial_head)
    for name in pending:
        keys = [key for _, directory, key in scan.by_wi.get(name, ()) if directory == lane.common_dir]
        if len(keys) != 1:
            if active:
                result.complete = False
            continue
        key = keys[0]
        identity = (key, name)
        if active:
            result.lane_worktrees[(key, session)] = pathlib.Path(info.cwd)
            result.lane_pending.setdefault((key, session), set()).add(name)
            if lane.verification is not None:
                result.lane_verification[(key, session)] = (pathlib.Path(info.cwd), *lane.verification)
        if active:
            result.selection.add(identity)
        if name in received:
            if active:
                result.wis.add(identity)
                result.receipts.add((session, key, name))
                result.targets.add(key)
            elif terminal:
                if handoff is not None:
                    result.pending_handoffs[identity] = handoff
                if info.status in {"failed", "interrupted"}:
                    result.failed_wis.add(identity)
        elif active:
            result.uncertain.add(key)
        if active and launched is not None:
            result.started[identity] = launched, begun or identity in scan.processing
