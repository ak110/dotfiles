"""通常の点検に使うWI・起動・受領の証拠を読み取る。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import subprocess
from collections.abc import Callable, Mapping
from functools import cache, partial
from typing import TYPE_CHECKING, Literal

from agent_toolkit._agents_server.progress_history import (
    checked,
    evidence_field,
    progress_coverage,
    read_timestamp,
    review_requests,
    review_response_times,
)
from agent_toolkit._common import json_lines, task_documents
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

if TYPE_CHECKING:
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot
    from agent_toolkit._common.session_registry import ResumeInfo, SessionResolution

_MAX_RECORD_BYTES = 512 * 1024
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_START_LINE = re.compile(r"^(\S+) (着手待ち|実着手|実再開): (\S+)$")
_MENTIONED_WI = re.compile(rf"(?<![\w.-]){DATED_NAME.pattern}(?![\w.-])")

type Publication = Literal["published", "not_covered", "unknown"]
type RepositoryIdentity = tuple[pathlib.Path, pathlib.Path, str]
type SelectionReader = Callable[[pathlib.Path, str], object]
type Reflection = tuple[bool | None, bool | None, float | None]
_UNKNOWN_REFLECTION: Reflection = (None, None, None)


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

    def for_wi(self, target: str, name: str) -> bool | None:
        if (target, name) in self.wis:
            return True
        if self.complete and target not in self.uncertain:
            return False
        return None


def read_evidence(path: pathlib.Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("点検資料が通常ファイルではない")
    with path.open("rb") as stream:
        data = stream.read(_MAX_RECORD_BYTES + 1)
    if len(data) > _MAX_RECORD_BYTES:
        raise ValueError("点検資料の読取上限を超えた")
    return data.decode("utf-8")


def _source(root: pathlib.Path, raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("証拠の参照がない")
    source = pathlib.Path(raw)
    if not source.is_absolute() or not source.resolve().is_relative_to(root.resolve()):
        raise ValueError("対象一覧が所有する証拠ではない")
    return read_evidence(source)


def _published(repo: pathlib.Path, integrated: str | None, public: str | None) -> Publication:
    if integrated is None or public is None:
        return "unknown"
    result = git.run(
        ["merge-base", "--is-ancestor", integrated, public],
        cwd=repo,
        capture_output=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    if result.returncode == 0:
        return "published"
    return "not_covered" if result.returncode == 1 else "unknown"


def _wait_receipt_names(path: pathlib.Path, session: str, current: SessionResolution, root: pathlib.Path) -> frozenset[str]:
    from agent_toolkit._agents_server import shared_layout, wait_delivery, wait_run  # pylint: disable=import-outside-toplevel

    owner = current.owner_root_session_id
    if owner is None or not path.is_absolute() or path.is_symlink() or not path.is_file():
        return frozenset()
    wait_root = shared_layout.status_directory(owner) / "wait-results"
    if path.resolve().parent.parent != wait_root.resolve() or path.stat().st_size > _MAX_RECORD_BYTES:
        return frozenset()
    run = wait_run.read_run(path)
    if (
        not isinstance(run, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun))
        or run.exit_code != 0
        or run.stream != "stdout"
        or session not in run.targets
    ):
        return frozenset()
    names: set[str] = set()
    for line in json_lines.split_lines(run.output):
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("session_id") != session:
            continue
        for notice in row.get("notices") or ():
            if not isinstance(notice, dict) or not isinstance(body := notice.get("body"), str):
                continue
            names.update(wait_delivery.assignment_wis(wait_delivery.assignment_notice_body(session, body)))
        if row.get("status") == "completed" and (receipt := row.get("agent_message_path")):
            body = _source(root, receipt)
            info = current.resume_info or current.handoff_info
            if info is not None and any(
                n == run.result_turns.get(session) and text.strip() == body.strip()
                for n, text in info.launch_info.final_responses
            ):
                names.update(wait_delivery.assignment_wis(body))
    return frozenset(names)


def _selection_document(root: pathlib.Path, path: str) -> object:
    import yaml  # pylint: disable=import-outside-toplevel

    try:
        return yaml.safe_load(_source(root, path))
    except OSError, ValueError, yaml.YAMLError:
        return None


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
    if not isinstance(head, str) or not _OID.fullmatch(head):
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
        body = checked(partial(_source, root, run.get("record_path")), "")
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
        or path != lane_records.session_directory(path.parent.name) / f"{lane}.json"
    ):
        return None
    record = json.loads(read_evidence(path))
    if (
        record["session_id"] != path.parent.name
        or record["lane"] != lane
        or record["base_branch"] != inputs.get("統合先branch")
        or record["selection_file"] != inputs.get("選定結果の出力先ファイル")
        or pathlib.Path(record["worktree"]).resolve() != pathlib.Path(info.cwd).resolve()
    ):
        return None
    saved = record["selection"]
    document = selection_document(root, record["selection_file"])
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
    initial = document.get(wi_selection.INITIAL_ALLOCATION_KEY) if isinstance(document, dict) else None
    initial_members = initial.get("レーン割当") if isinstance(initial, dict) else None
    lane_start = checked(partial(read_timestamp, inputs.get("レーン開始時刻"), float("inf")), None)
    selected_by = (
        {name: lane_start for name in pending | integrated if initial_members.get(name) == lane}
        if lane_start is not None and isinstance(initial_members, dict)
        else {}
    )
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
        and _OID.fullmatch(head)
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


def _starts(
    root: pathlib.Path, inputs: dict, pending: frozenset[str], now: float, *, integrated: frozenset[str]
) -> tuple[dict[str, tuple[float, bool]], dict[str, float]]:
    events: dict[str, tuple[float, bool]] = {}
    selected: dict[str, float] = {}
    lines = _source(root, inputs.get("引き継ぎ記録先")).splitlines()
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
    for session, record in tracked.items():
        _assigned_session(assign, session, record, root)
    if live is not None:
        covered = _lane_reviews(assign, {session for _, session in result.lane_worktrees})
        if live.keys() - tracked.keys() - covered:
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
        body = checked(partial(_source, root, str(main)), None)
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
                    _read_review(scan.result, session, info, inputs, active, scan.now)
                elif active:
                    scan.result.unassigned_sessions += 1
    return covered


def _assign_freeform(scan: _AssignmentScan, info: ResumeInfo) -> None:
    names = set(_MENTIONED_WI.findall(info.launch_info.prompt))
    cwd = pathlib.Path(info.cwd)
    if names and cwd.is_absolute() and (directory := _publication_common(cwd)) is not None:
        keys = {key for common, key in scan.target_keys if common == directory}
        if len(keys) == 1:
            key = next(iter(keys))
            scan.result.wis.update((key, name) for name in names)
            return
    scan.result.unassigned_sessions += 1


def _assigned_session(scan: _AssignmentScan, session: str, record: object, root: pathlib.Path) -> None:
    from agent_toolkit._common import session_registry  # pylint: disable=import-outside-toplevel

    result, live = scan.result, scan.live

    def uncertain() -> None:
        result.complete = False

    if not isinstance(record, dict) or record.get("owner_agent_id") != "main":
        if live is not None and session in live:
            uncertain()
        return
    current = checked(partial(session_registry.resolve, session), None)
    if current is None or current.owner_root_session_id != scan.owner:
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
        _publication_result(result, info, terminal, scan.now)
        if terminal:
            _read_deferred_observations(result, info, inputs, scan.by_wi)
        return
    if role == "exec-review":
        _read_review(result, session, info, inputs, active, scan.now)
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
    lane = checked(partial(_current_lane, info, inputs, root, scan.selection_document), None)
    if lane is None:
        if active:
            uncertain()
        return
    observations, integrated = lane.observations, lane.integrated
    planned = scan.plans.get(pathlib.Path(info.cwd).resolve(), set()) if active else set()
    pending = lane.pending | (planned - integrated)
    names = pending | observations | integrated
    handoff = _terminal_handoff(scan, session, info) if terminal and pending else None
    received = _read_receipt(record, session, current, root, names)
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


def _review_fields(session: str, response: str) -> tuple[str, int] | None:
    from agent_toolkit._atk.managed_temp import find_session_temp  # pylint: disable=import-outside-toplevel

    lines = response.splitlines()
    if source := evidence_field(lines, "正式原本", bullet=False):
        root = find_session_temp(session)
        review = checked(partial(_source, root, source), None) if root is not None else None
        lines = review.splitlines() if review is not None else []
    head = evidence_field(lines, "レビューHEAD", bullet=False) or ""
    count = evidence_field(lines, "未解決の指摘数", bullet=False) or ""
    if not _OID.fullmatch(head) or not re.fullmatch(r"[0-9]{1,6}", count):
        return None
    return head, int(count)


def _read_review(result: Assignments, session: str, info: ResumeInfo, inputs: dict[str, str], active: bool, now: float) -> None:
    cwd = pathlib.Path(info.cwd)
    when = checked(partial(read_timestamp, info.session_updated_at, now), None)
    if not cwd.is_absolute() or when is None:
        return
    previous = result.latest_review.get(cwd)
    if "\n## 前任からの引き継ぎ\n" in info.launch_info.prompt:
        result.handoffs[session] = info.launch_info.created_at
    problem = None
    rounds, requests, (expected_head, round_number) = review_requests(
        inputs.get("対象HEAD", ""), inputs.get("round", "1"), info.launch_info.followup_prompts
    )
    exact = len(requests) == info.turn_seq
    latest = max(turn for turn, request in enumerate(requests, 1) if request) if exact else info.turn_seq
    if latest == info.turn_seq and not active and info.status in {"failed", "interrupted"}:
        problem = "実行レビューの終了を確認（結果なし）"
    history: set[int] = set()
    earlier_result: tuple[str, str | None] | None = None
    for turn, response in info.launch_info.final_responses:
        candidate = requests[turn - 1] if exact and 1 <= turn <= info.turn_seq else None
        if (exact and candidate is None) or (fields := _review_fields(session, response)) is None:
            continue
        reviewed_head, remaining = fields
        review_round = candidate[1] if candidate else round_number
        failure = f"実行レビュー第{review_round}回の未解決{remaining}件"
        if turn == info.turn_seq and not active and info.status == "completed":
            expected_head = reviewed_head
            if remaining and re.fullmatch(r"[0-9]{1,6}", review_round) and int(review_round) > 1:
                problem = failure
                result.review_failures[(session, turn)] = when
        elif turn < info.turn_seq:
            candidates = (
                ({review_round} if candidate[0] == reviewed_head else set()) if candidate else rounds.get(reviewed_head, set())
            )
            later = {value for value in candidates if re.fullmatch(r"[0-9]{1,6}", value) and int(value) > 1}
            if remaining and later and candidates == later:
                history.add(turn)
            elif remaining and (later or not candidates):
                result.review_history_missing = True
            if turn == latest and candidates:
                earlier_result = reviewed_head, failure if remaining and later else None
    if history or earlier_result is not None:
        wanted = history | {latest} if earlier_result is not None else history
        timestamps = review_response_times(session, info.engine, wanted, info.launch_info.final_responses, now)
        result.review_failures.update({(session, turn): timestamps[turn] for turn in history & timestamps.keys()})
        result.review_history_missing |= not history <= timestamps.keys()
        if earlier_result is not None and latest in timestamps:
            when, (expected_head, problem) = timestamps[latest], earlier_result
        elif latest != info.turn_seq:
            return
    elif latest != info.turn_seq:
        return
    if previous is None or previous[0] < when:
        result.latest_review[cwd] = (when, expected_head, problem)


def _review_input_is_current(cwd: pathlib.Path, head: str) -> bool:
    if not _OID.fullmatch(head):
        return False
    result = git.run(
        ["rev-parse", "--verify", "HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=2.0,
        recover_stale_lock=False,
    )
    return result.returncode == 0 and result.stdout.strip() == head


def review_problems(assigned: Assignments) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        (target, session, fact)
        for (target, session), cwd in sorted(assigned.lane_worktrees.items())
        if (review := assigned.latest_review.get(cwd)) is not None
        and (fact := review[2]) is not None
        and checked(partial(_review_input_is_current, cwd, review[1]), False)
    )


def _terminal_handoff(scan: _AssignmentScan, session: str, info: ResumeInfo) -> str | None:
    from agent_toolkit._agents_server import retained_results  # pylint: disable=import-outside-toplevel

    stamp = checked(partial(read_timestamp, info.session_updated_at, scan.now), None)
    responses = info.launch_info.final_responses
    if info.status != "completed" or stamp is None or scan.now - stamp < 1800.0 or not responses:
        return None
    first = responses[-1][1].split("\n", 1)[0]
    if first not in {"実装完了", "統合準備完了"}:
        return None
    if retained_results.read_retained_result(scan.owner, session, expected_turn_seq=info.turn_seq) is not None:
        return "完了返却が未回収"
    return "次工程の担当未確認"


def _publication_result(assigned: Assignments, info: ResumeInfo, terminal: bool, now: float) -> None:
    cwd = pathlib.Path(info.cwd)
    stamp = checked(partial(read_timestamp, info.session_updated_at, now), None)
    if not cwd.is_absolute() or stamp is None:
        return
    previous = assigned.publication_results.get(cwd)
    if previous is not None and previous[0] >= stamp:
        return
    responses = info.launch_info.final_responses
    lines = responses[-1][1].splitlines() if responses and responses[-1][0] == info.turn_seq else []
    issue = None
    if terminal and (evidence_field(lines, "CIの結果", bullet=False) == "CI修正待ち" or lines[:1] == ["状態: incomplete"]):
        issue = "公開CIの修正待ち"
    elif terminal and (info.status in {"failed", "interrupted"} or evidence_field(lines, "続行できない理由", bullet=False)):
        issue = "公開工程が中断。CI・反映の完了と再開位置を確認する"
    elif not terminal and now - stamp >= 1800:
        issue = "公開担当は稼働中。CI・反映の進行や待機は担当の記録を確認する"
    head = evidence_field(lines, "ベースbranchのHEAD", bullet=False)
    assigned.publication_results[cwd] = stamp, issue, head if head and _OID.fullmatch(head) else None


def publication_problems(snapshot: ProgressWiSnapshot, assigned: Assignments) -> tuple[tuple[str, str], ...]:
    if not any(issue for _, issue, _ in assigned.publication_results.values()):
        return ()
    latest: dict[str, tuple[float, str | None]] = {}
    for cwd, (stamp, issue, head) in assigned.publication_results.items():
        scopes = [row.repository for row in snapshot.repositories if row.repository.worktree == cwd]
        if not scopes and (common := _publication_common(cwd)) is not None:
            scopes = [row.repository for row in snapshot.repositories if row.repository.common_dir == common]
        if not scopes:
            continue
        if len(scopes) != 1:
            exact = [
                scope
                for scope in scopes
                if head and scope.branch and checked(partial(_matches_branch_head, scope.worktree, scope.branch, head), False)
            ]
            if len(exact) == 1:
                scopes = exact
            elif issue:
                key = "、".join(sorted(scope.key for scope in scopes))
                latest[key] = stamp, f"公開結果の系統を未確認（{issue}）"
                continue
            else:
                continue
        key = scopes[0].key
        if key not in latest or latest[key][0] < stamp:
            latest[key] = stamp, issue
    return tuple((key, issue) for key, (_, issue) in sorted(latest.items()) if issue is not None)


def _matches_branch_head(cwd: pathlib.Path, branch: str, head: str) -> bool:
    result = git.run(
        ["rev-parse", "--verify", f"refs/heads/{branch}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=2.0,
        recover_stale_lock=False,
    )
    return result.returncode == 0 and result.stdout.strip() == head


def verification_problems(assigned: Assignments) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        (target, session, issue)
        for (target, session), (cwd, head, issue) in sorted(assigned.lane_verification.items())
        if not head or checked(partial(_review_input_is_current, cwd, head), False)
    )


def _read_deferred_observations(
    result: Assignments, info: ResumeInfo, inputs: dict[str, str], by_wi: dict[str, list[RepositoryIdentity]]
) -> None:
    if info.status != "completed" or not info.launch_info.final_responses:
        return
    _, response = info.launch_info.final_responses[-1]
    if not response.startswith("公開完了\n") or len(response) > _MAX_RECORD_BYTES:
        return
    lines = response.splitlines()
    try:
        offered = json.loads(inputs.get("延期adopt", "[]"))
        returned = json.loads(evidence_field(lines, "反映後の観測だけが残るAWI") or "{}")
    except ValueError:
        return
    if (
        not isinstance(offered, list)
        or not isinstance(returned, dict)
        or not isinstance(target := returned.get("対象"), str)
        or not isinstance(observations := returned.get("AWI"), list)
    ):
        return
    names = {row["awi"] for row in offered if isinstance(row, dict) and isinstance(row.get("awi"), str)}
    accepted = {name for name in observations if isinstance(name, str) and DATED_NAME.fullmatch(name)} & names
    cwd = pathlib.Path(info.cwd)
    if not cwd.is_absolute():
        return
    cwd = cwd.resolve()
    common = cache(_publication_common)
    for name in accepted:
        possible = [(path, directory) for path, directory, key in by_wi.get(name, ()) if key == target]
        if len(possible) == 1 and (cwd == possible[0][0] or common(cwd) == possible[0][1]):
            result.observation_only.add((target, name))


def _publication_common(cwd: pathlib.Path) -> pathlib.Path | None:
    try:
        output = git.run(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=2.0,
            recover_stale_lock=False,
        )
        common = pathlib.Path(output.stdout.strip())
        return common.resolve() if output.returncode == 0 and common.is_absolute() else None
    except OSError, ValueError, subprocess.SubprocessError:
        return None


def _read_receipt(
    record: dict, session: str, current: SessionResolution, root: pathlib.Path, wanted: frozenset[str]
) -> frozenset[str]:
    raw = record.get("progress_receipt")
    bindings = raw.get("wis") if isinstance(raw, dict) else None
    if not isinstance(bindings, dict):
        return frozenset()
    by_source: dict[str, set[str]] = {}
    for name in wanted:
        if isinstance(path := bindings.get(name), str):
            by_source.setdefault(path, set()).add(name)
    names: set[str] = set()
    for path, expected in by_source.items():
        received: frozenset[str] = checked(
            partial(_wait_receipt_names, pathlib.Path(path), session, current, root), frozenset()
        )
        names.update(received & expected)
    return frozenset(names)


def _upstream(worktree: pathlib.Path, branch: str) -> str | None:
    reference = f"refs/heads/{branch}"
    result = git.run(
        ["for-each-ref", "--format=%(refname) %(upstream)", "--", reference],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=2.0,
        recover_stale_lock=False,
    )
    if result.returncode:
        return None
    for line in result.stdout.splitlines():
        name, _, remote = line.partition(" ")
        if name == reference and remote.startswith("refs/remotes/"):
            return remote
    return None


def awaiting_push(scope: RepositorySnapshot, assigned: Assignments, names: frozenset[str]) -> tuple[str, ...]:
    needs_push = []
    upstream = cache(_upstream)
    contains = cache(_published)
    for wi in sorted(names):
        if (location := assigned.integrations.get((scope.repository.key, wi))) is None:
            continue
        head, branch = location
        worktree = scope.repository.worktree
        remote = checked(partial(upstream, worktree, branch), None)
        publication = checked(partial(contains, worktree, head, remote), "unknown")
        if publication == "not_covered":
            needs_push.append(wi)
    return tuple(needs_push)


def _last_commit(worktree: pathlib.Path, now: float) -> float | None:
    result = git.run(
        ["log", "-1", "--format=%ct", "HEAD", "--"],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    value = result.stdout.strip()
    if result.returncode or not value.isdecimal():
        return None
    stamp = float(value)
    return stamp if stamp <= now else None


def worktree_activity(assigned: Assignments) -> dict[tuple[str, str], bool]:
    import psutil  # pylint: disable=import-outside-toplevel

    if not assigned.lane_worktrees:
        return {}
    paths = {key: path.resolve() for key, path in assigned.lane_worktrees.items()}
    active = dict.fromkeys(paths, False)
    for process in psutil.process_iter(("cwd",), ad_value=None):
        if process.pid in assigned.executor_pids or process.pid == os.getpid():
            continue
        if not (cwd := process.info["cwd"]):
            continue
        for key, path in paths.items():
            if not active[key] and pathlib.Path(cwd).is_relative_to(path):
                active[key] = True
    return active


def stalled_lanes(
    assigned: Assignments,
    now: float,
    interval: float,
    *,
    active_commands: dict[tuple[str, str], bool] | None = None,
) -> tuple[tuple[str, str, float, float], ...]:
    if assigned.live_sessions is None:
        return ()
    last_commit = cache(_last_commit)
    items = []
    for (key, session), worktree in assigned.lane_worktrees.items():
        activity = checked(partial(read_timestamp, assigned.last_activity.get(session), now), None)
        if activity is None or now - activity < interval:
            continue
        latest = checked(partial(last_commit, worktree, now), None)
        if latest is not None and now - latest >= interval:
            items.append((key, session, activity, latest))
    if not items:
        return ()
    activity_by_lane = worktree_activity(assigned) if active_commands is None else active_commands
    return tuple(sorted(item for item in items if activity_by_lane.get(item[:2]) is False))


def reflection(
    scope: RepositorySnapshot, text: str, now: float, ancestry: Callable[[pathlib.Path, str, str], Publication]
) -> Reflection:
    from agent_toolkit._atk.wi import headings  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.constants import OBSERVATION_RESUME_HEADING  # pylint: disable=import-outside-toplevel

    lines = headings.last_h2_section_lines(text, OBSERVATION_RESUME_HEADING) or ()
    waiting = evidence_field(lines, "観測待機")
    wait_until = checked(partial(read_timestamp, evidence_field(lines, "観測できる最も早い時刻"), now, future=True), None)
    if wait_until is not None and wait_until > now:
        return None, True, None
    waiting_flag = False if waiting == "なし" else None
    raw = evidence_field(lines, "観測先への反映")
    if raw is None:
        return None, waiting_flag, None
    evidence = json.loads(raw)
    if not isinstance(evidence, dict) or not all(
        isinstance(evidence.get(field), str) and evidence[field].strip() for field in ("環境", "結果")
    ):
        return None, waiting_flag, None
    if evidence.get("対象") != scope.repository.key or evidence["環境"] != evidence_field(lines, "観測環境"):
        return None, waiting_flag, None
    published = evidence.get("公開HEAD")
    integrated = evidence_field(lines, "実装commit")
    if (
        not isinstance(published, str)
        or not _OID.fullmatch(published)
        or not integrated
        or not _OID.fullmatch(integrated)
        or ancestry(scope.repository.worktree, integrated, published) != "published"
    ):
        return None, waiting_flag, None
    reflected_at = read_timestamp(evidence.get("反映確認時刻"), now)
    if reflected_at is None:
        return None, waiting_flag, None
    return True, waiting_flag, max(reflected_at, wait_until) if wait_until is not None else None


def read_reflections(scope: RepositorySnapshot, observations: frozenset[str], now: float) -> dict[str, Reflection]:
    ancestry = cache(_published)
    return {
        path.name: checked(partial(reflection, scope, body, now, ancestry), _UNKNOWN_REFLECTION)
        for path, _, body, _, _ in scope.entries
        if path.name in observations
    }
