"""進捗点検の要対応項目の集計と分類を共有する。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import math
import os
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable, Sequence
    from typing import Any

    from agent_toolkit._agents_server import progress_evidence, progress_evidence_lifecycle
    from agent_toolkit._atk.loop.lane_presence import Usage
    from agent_toolkit._atk.wi.formatters import NewWorkItem
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot
    from agent_toolkit._atk.wi.listing_candidates import Divisions

SELF_CHECK_INTERVAL_SECONDS = 30 * 60
WAIT_SECONDS = 15 * 60
OVERRUN_MULTIPLIER = 2
REPRESENTATIVE_CHARS = 72

CATEGORY_LABELS: dict[str, str] = {
    "pending_merge": "取り込み前のマージ用AWI",
    "new_wi": "処理可能な新着WI",
    "tracked_merge": "取り込み結果待ち（再割当不要）",
    "answered_uwi": "回答済みで未着手のUWI",
    "overrun": "見込み超過",
    "unpushed": "統合済み・未反映",
    "old_integrated": "旧統合済み表示の要照合",
    "observation_owner": "反映後観測の担当なし",
    "late_start": "着手・再開待ち",
    "unassigned": "処理可能な担当なし",
    "unassigned_target": "対象担当なし",
    "handoff": "担当の引継・途中終了",
    "lane_issue": "公開・検証・レビューの要確認",
    "stalled": "レーンの停滞・遊休候補",
    "transfer": "移管の要照合",
    "unconfirmed": "未確認",
}
VALID_CATEGORIES: tuple[str, ...] = tuple(CATEGORY_LABELS.keys())

type CheckStatus = Literal["clear", "waiting", "unknown", "action"]


@dataclasses.dataclass(frozen=True)
class ProgressCategory:
    key: str
    label: str
    items: tuple[str, ...]
    representative: str


def format_elapsed(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}分"
    hours, rest = divmod(minutes, 60)
    return f"{hours}時間{rest}分" if rest else f"{hours}時間"


def clip_text(text: str, limit: int = REPRESENTATIVE_CHARS) -> str:
    single = " ".join(text.split())
    return single if len(single) <= limit else single[: limit - 1] + "…"


def observation_status(
    *,
    reflected: bool | None,
    assigned: bool | None,
    waiting: bool | None,
    available_since: float | None,
    now: float,
) -> CheckStatus:
    if waiting is True or reflected is False:
        return "waiting"
    if reflected is None or assigned is None or waiting is None:
        return "unknown"
    if assigned:
        return "clear"
    if available_since is None or not math.isfinite(available_since) or available_since > now:
        return "unknown"
    return "action" if now - available_since >= SELF_CHECK_INTERVAL_SECONDS else "clear"


def start_status(
    *,
    selected: bool | None,
    started: bool | None,
    waiting: bool | None,
    ready_since: float | None,
    now: float,
) -> CheckStatus:
    if selected is False or started is True:
        return "clear"
    if waiting is True:
        return "waiting"
    if selected is None or started is None or waiting is None:
        return "unknown"
    if ready_since is None or not math.isfinite(ready_since) or ready_since > now:
        return "unknown"
    return "action" if now - ready_since >= SELF_CHECK_INTERVAL_SECONDS else "clear"


def assignment_status(*, processable_count: int | None, assigned: bool | None) -> CheckStatus:
    if processable_count is None:
        return "unknown"
    if processable_count == 0 or assigned is True:
        return "clear"
    return "unknown" if assigned is None else "action"


def current_restart(notes: pathlib.Path, path: pathlib.Path, body: str, at: float, revision: str | None = None) -> bool:
    from agent_toolkit._atk.wi import observation_record
    from agent_toolkit._git import command as git

    modes = observation_record.latest_lines(body)
    if not modes or not path.is_relative_to(notes):
        return False
    mode = next((i for i, line in enumerate(modes) if line.strip()), None)
    if mode is None or modes[mode].strip() != "- 再開区分: 再実装へ戻す":
        return False
    row = observation_record.records(body)[-1].body_start + mode
    result = git.run(
        [
            "blame",
            "--line-porcelain",
            "-L",
            f"{row + 1},{row + 1}",
            *([revision] if revision else []),
            "--",
            str(path.relative_to(notes)),
        ],
        cwd=notes,
        capture_output=True,
        text=True,
        timeout=2.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    if result.returncode:
        return False
    fields = result.stdout.splitlines()
    if not fields or not fields[0].split() or not fields[0].split()[0].strip("0"):
        return False
    boundary = next((line.removeprefix("committer-time ") for line in fields if line.startswith("committer-time ")), "")
    return boundary.isascii() and boundary.isdigit() and len(boundary) < 12 and at >= int(boundary)


type TransferStatus = Literal[
    "完了",
    "待機中",
    "操作・終了の根拠未確認",
    "新担当が実受領済み・旧担当の終了待ち",
    "起動受付のみ・実受領未確認",
    "未実行",
    "旧担当は終了・新担当の実受領なし",
]


def transfer_status(
    assigned: progress_evidence.Assignments, *, target: str, wi: str, previous: str, successor: str | None, waiting: bool
) -> TransferStatus:
    live = assigned.live_sessions
    received = successor is not None and (successor, target, wi) in assigned.receipts
    ended = previous in assigned.terminal_sessions
    if ended and received:
        return "完了"
    if waiting:
        return "待機中"
    if live is None:
        return "操作・終了の根拠未確認"
    if successor is not None and successor in live:
        return "新担当が実受領済み・旧担当の終了待ち" if received else "起動受付のみ・実受領未確認"
    if not assigned.complete or (previous not in live and not ended):
        return "操作・終了の根拠未確認"
    return "未実行" if previous in live else "旧担当は終了・新担当の実受領なし"


def transfers(
    root: pathlib.Path,
    assigned: progress_evidence.Assignments,
    targets: frozenset[str],
    now: float,
) -> tuple[str, ...]:
    import json
    from functools import partial

    from agent_toolkit._agents_server import progress_evidence_lifecycle, progress_history
    from agent_toolkit._agents_server.shared_layout import valid_session_id
    from agent_toolkit._atk.wi import headings
    from agent_toolkit._common.wi_layout import DATED_NAME

    contract = root / "work-contract.md"
    if not contract.is_file():
        return ()
    body = progress_history.checked(partial(progress_evidence_lifecycle.read_evidence, contract), None)
    if body is None:
        return ("オーケストレーターが決めた移管の根拠未確認（作業契約を読めない）",)
    prefix = "- 移管: "
    details: list[str] = []
    scheduled: dict[tuple[str, str, str], str] = {}
    for line in headings.last_h2_section_lines(body, "完遂事項") or ():
        if not line.startswith(prefix):
            continue
        row = progress_history.checked(partial(json.loads, line.removeprefix(prefix)), None)
        if not isinstance(row, dict):
            details.append("オーケストレーターが決めた移管の根拠未確認（作業契約の移管行が不正）")
            continue
        target, wi, previous, successor = (row.get(key) for key in ("対象", "WI", "旧担当", "新担当"))
        if (
            not isinstance(target, str)
            or not isinstance(wi, str)
            or not isinstance(previous, str)
            or target not in targets
            or not DATED_NAME.fullmatch(wi)
            or previous == successor
            or not valid_session_id(previous)
            or (successor is not None and (not isinstance(successor, str) or not valid_session_id(successor)))
        ):
            details.append("オーケストレーターが決めた移管の根拠未確認（対象・担当の対応を確かめる）")
            continue
        deadline = progress_history.checked(
            partial(progress_history.read_timestamp, row.get("再確認時刻"), now, future=True), None
        )
        reason = row.get("待機理由")
        waiting = deadline is not None and deadline > now and isinstance(reason, str) and bool(reason.strip())
        status = transfer_status(assigned, target=target, wi=wi, previous=previous, successor=successor, waiting=waiting)
        if status == "待機中" and deadline is not None:
            scheduled[(previous, target, wi)] = f"{row['再確認時刻']}、{reason}"
        if status != "完了":
            suffix = f"（{scheduled[(previous, target, wi)]}）" if (previous, target, wi) in scheduled else ""
            details.append(
                f"{target} {wi}: オーケストレーターが決めた移管（{status}）{suffix}。作業契約と担当の操作・受領を照合する"
            )
    return tuple(details)


def time_overruns(
    scope: RepositorySnapshot,
    processing: dict[str, float] | None,
    selected: dict[tuple[str, str], float],
    now: float,
    *,
    selection: frozenset[tuple[str, str]] = frozenset(),
    waiting: frozenset[str] = frozenset(),
    completed: frozenset[str] = frozenset(),
) -> tuple[tuple[tuple[str, float, float, int, bool], ...], tuple[str, ...]] | None:
    from functools import partial
    from statistics import median

    from agent_toolkit._agents_server.progress_history import (
        checked,
        evidence_field,
        read_timestamp,
    )
    from agent_toolkit._atk.wi import constants, headings
    from agent_toolkit._atk.wi.entry_text import parse_frontmatter

    if processing is None:
        return None
    key = scope.repository.key
    durations: list[float] = []
    for path, _, body, state, kind in scope.entries:
        if state == constants.WI_STATE_ADOPTED and kind == constants.WI_TYPE_AWI and path.name in processing:
            # 終了済みWIの本文は省かれることがあるため、frontmatterの採用日時を先に使う。  # pyfltr: allow-comment
            adopted_at = (parse_frontmatter(body) or ({}, ""))[0].get("adopted_at")
            if adopted_at is None:
                adopted_at = evidence_field(headings.last_h2_section_lines(body, "処理結果") or (), "処理日時")
            ended = checked(partial(read_timestamp, adopted_at, now), None)
            if ended is not None and ended > processing[path.name]:
                durations.append(ended - processing[path.name])
    if len(durations) < 3:
        return None
    estimate = (median(durations), len(durations))
    overdue = []
    missing = []
    ready = frozenset(scope.readiness.ready)
    for path, _, _, state, kind in scope.entries:
        name = path.name
        if kind != constants.WI_TYPE_AWI or name in (waiting | completed) or name in scope.readiness.blocked_reasons:
            continue
        identity = (key, name)
        selection_stamp = selected.get(identity)
        if state != constants.WI_STATE_PROCESSING and (
            state != constants.WI_STATE_INBOX or name not in ready or (selection_stamp is None and identity not in selection)
        ):
            continue
        stamp = processing.get(path.name) if state == constants.WI_STATE_PROCESSING else None
        from_selection = stamp is None
        if stamp is None:
            stamp = selection_stamp
        if stamp is None:
            missing.append(name)
        elif now - stamp > estimate[0]:
            overdue.append((name, now - stamp, *estimate, from_selection))
    return tuple(sorted(overdue)), tuple(sorted(missing))


type Overrun = tuple[str, float, float, int, bool]


NEW_LANE_MIN_WIS = 8
"""稼働中のレーンがある時に、新しいレーンを起こす未割当WIの最少件数。

これ未満なら新しいレーンを作らず、稼働中のレーンへ加える（`agent-toolkit:process-wi/references/selection.md`「レーン分けと配分」）。
pyfltr: allow-comment
"""


def new_lane_wis(unassigned: tuple[str, ...], *, running: bool) -> tuple[str, ...]:
    """新しいレーンを起こして割り当てられる未割当WIを返す。

    稼働中のレーンが無ければ件数によらず全件を、あれば最少件数に届いた時だけ全件を返し、届かなければ空を返す。
    稼働中のレーンとの書き込みの重なりは、割り当てを待つ理由にならないため見ない。
    pyfltr: allow-comment
    """
    if not running or len(unassigned) >= NEW_LANE_MIN_WIS:
        return unassigned
    return ()


@dataclasses.dataclass(frozen=True)
class ScopeEvidence:
    observations: frozenset[str]
    reflections: dict[str, progress_evidence_lifecycle.Reflection]
    ready: set[str]
    unassigned: set[str]
    live_lanes: set[str]
    assignment: CheckStatus
    available_wis: tuple[str, ...]
    overruns: tuple[tuple[Overrun, ...], tuple[str, ...]] | None
    registered_wis: tuple[frozenset[str], ...] = ()
    scheduled_observations: frozenset[str] = frozenset()
    observation_deadlines: tuple[tuple[str, str], ...] = ()
    divisions: Divisions | None = None
    usage: Usage | None = None


def elsewhere(scope: RepositorySnapshot) -> frozenset[str]:
    """別の場所が持つ処理中のWI。その場所の照会が扱うため、この場所の上限と要対応から除く。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import constants, frontmatter, lease

    here = None
    found = set()
    for path, _, text, state, _kind in scope.entries:
        if state != constants.WI_STATE_PROCESSING:
            continue
        here = here or lease.observer().place
        if lease.held_elsewhere((frontmatter.parse_frontmatter(text) or ({}, ""))[0], here=here):
            found.add(path.name)
    return frozenset(found)


def observation_deadlines(
    scope: RepositorySnapshot, observations: frozenset[str], now: float
) -> tuple[frozenset[str], tuple[tuple[str, str], ...]]:
    from functools import partial

    from agent_toolkit._agents_server import progress_history
    from agent_toolkit._atk.wi import constants, observation_record

    scheduled = set()
    problems = []
    others = elsewhere(scope)
    for path, _, text, state, _kind in scope.entries:
        if state != constants.WI_STATE_PROCESSING or path.name not in observations or path.name in others:
            continue
        lines = observation_record.latest_lines(text) or ()
        if next((line.rstrip() for line in lines if line.strip()), "") != constants.OBSERVATION_ONLY_RESUME_LINE:
            continue
        value = progress_history.evidence_field(lines, "確認期限")
        deadline = progress_history.checked(partial(progress_history.read_timestamp, value, now, future=True), None)
        if deadline is not None and now < deadline:
            scheduled.add(path.name)
        else:
            reason = (
                "expired"
                if deadline is not None
                else ("invalid" if any(line.startswith("- 確認期限:") for line in lines) else "missing")
            )
            problems.append((path.name, reason))
    return frozenset(scheduled), tuple(sorted(problems))


def inspect_scope(
    scope: RepositorySnapshot,
    assigned: progress_evidence.Assignments,
    now: float,
    processing_times: Callable[[pathlib.Path, float, str], dict[str, float] | None],
    lane_rows: list[dict[str, Any]] | None = None,
) -> ScopeEvidence:
    """`lane_rows`は`lane_presence.resources`の結果で、対象をまたいで使い回す。省略時はその場で読む。  pyfltr: allow-comment"""
    from agent_toolkit._agents_server import progress_evidence_lifecycle
    from agent_toolkit._atk import lane_create, lane_records
    from agent_toolkit._atk.loop import lane_presence, runner, selection
    from agent_toolkit._atk.wi import constants, listing, listing_candidates

    key = scope.repository.key
    selected = frozenset(name for target, name in assigned.observation_only if target == key)
    observations = frozenset(listing.recorded_observation_wis(scope, selected=selected))
    scheduled_observations, deadline_problems = observation_deadlines(scope, observations, now)
    reflections = progress_evidence_lifecycle.read_reflections(scope, observations, now)
    others = elsewhere(scope)
    ready = set(scope.readiness.ready).intersection(entry[0].name for entry in scope.candidates) - others
    registered = tuple(
        frozenset(lane_records.allocation(record)["lane_wis"]) for _path, record in lane_create.slot_records(scope.repository)
    )
    divisions = selection.observer(runner.root()).divisions(scope)
    unassigned = set(divisions.names(listing_candidates.UNASSIGNED)).difference(*registered)
    usage = lane_presence.usage(scope, lane_presence.resources()[0] if lane_rows is None else lane_rows)
    live_lanes = {session for target, session in assigned.lane_worktrees if target == key}
    assignment = assignment_status(
        processable_count=len(ready),
        assigned=True if key in assigned.targets else False if assigned.complete and key not in assigned.uncertain else None,
    )
    overruns = ((), ())
    if any(
        state == constants.WI_STATE_PROCESSING or (state == constants.WI_STATE_INBOX and (key, path.name) in assigned.selection)
        for path, _, _, state, kind in scope.entries
        if kind == constants.WI_TYPE_AWI
    ):
        overruns = time_overruns(
            scope,
            processing_times(scope.private_notes, now, scope.revision or "HEAD"),
            assigned.selected_by,
            now,
            selection=frozenset(assigned.selection),
            completed=frozenset(wi for wi, (reflected, _, _) in reflections.items() if reflected is True) | others,
            waiting=scheduled_observations
            | frozenset(
                wi
                for wi, (_, waiting, available) in reflections.items()
                if waiting is True or (available is not None and available > now)
            ),
        )
    available = ()
    if unassigned and len(usage.states) < usage.limit:
        available = new_lane_wis(tuple(sorted(unassigned)), running=bool(registered))
    return ScopeEvidence(
        observations,
        reflections,
        ready,
        unassigned,
        live_lanes,
        assignment,
        available,
        overruns,
        registered,
        scheduled_observations,
        deadline_problems,
        divisions,
        usage,
    )


def classify_new_wis(rows: Sequence[NewWorkItem]) -> tuple[list[NewWorkItem], list[NewWorkItem], list[NewWorkItem]]:
    pending_merges = [row for row in rows if row.merge_pending != "processing" and (row.merge_pending or row.has_merge_branch)]
    tracked = [row for row in rows if row.merge_pending == "processing"]
    regular = [row for row in rows if not row.answered_inbox and row not in pending_merges and row not in tracked]
    return pending_merges, regular, tracked


def priority_publications(
    progress: ProgressWiSnapshot,
    assigned: progress_evidence.Assignments,
    extra_selections: tuple[pathlib.Path, ...] = (),
) -> tuple[list[dict[str, str]], list[pathlib.Path]]:
    from agent_toolkit._agents_server import progress_evidence, progress_evidence_lifecycle

    selections: dict[tuple[str, str, str, str], set[tuple[str | None, tuple[pathlib.Path, str] | None]]] = {}
    unreadable = []
    for path in sorted(set(extra_selections) | assigned.selections):
        parsed = progress_evidence.priority_selections(path.absolute())
        if parsed is None:
            unreadable.append(path)
        else:
            for repo, branch, name, lane, head, record in parsed:
                checked_reflection = (path.absolute().parent, record) if record is not None else None
                selections.setdefault((repo, branch, name, lane), set()).add((head, checked_reflection))
    rows = []
    for scope in progress.repositories:
        if scope.problem:
            continue
        repo = scope.repository
        for (repo_id, branch, name, lane), evidence in sorted(selections.items()):
            if repo_id != repo.repo_id or repo.branch not in (None, branch):
                continue
            if len(evidence) == 1:
                head, reflection = next(iter(evidence))
                stage, action = progress_evidence_lifecycle.priority_publication(
                    scope, assigned, name, lane, branch, expected_head=head, reflection_record=reflection
                )
            else:
                stage, action = "unknown", "先行公開を指す選定原本が複数あるため同じ公開単位を照合する"
            rows.append({"target": repo.key, "branch": branch, "wi": name, "lane": lane, "stage": stage, "next_action": action})
    return rows, unreadable


PRIORITY_PUBLICATION_STAGES = {
    "ci_failed": "CI失敗",
    "awaiting_reflection": "CI成功・反映未確認",
    "reflected": "反映済み",
    "ready": "起動候補",
    "running": "稼働中",
    "blocked": "解除条件待ち",
    "unknown": "証拠未確認",
}


def collect_progress_findings(
    session_id: str,
    progress: ProgressWiSnapshot,
    now: float,
    state: dict,
) -> tuple[dict[str, ProgressCategory], progress_evidence.Assignments, set[str], set[str], bool]:
    from functools import cache, partial

    from agent_toolkit._agents_server import progress_evidence, progress_evidence_lifecycle, progress_history
    from agent_toolkit._agents_server.progress_history import processing_times
    from agent_toolkit._atk.loop import lane_presence
    from agent_toolkit._atk.managed_temp import find_session_temp
    from agent_toolkit._atk.wi import constants, observation_record, uwi_scan

    assigned = progress_evidence.assignments(session_id, progress, state, now)
    processing_times_at = cache(processing_times)
    complete = assigned.complete
    overrun_rows: list[tuple[float, str, str, str]] = []
    unpushed_rows: list[tuple[str, str]] = []
    old_integrated_rows: list[tuple[str, str, str]] = []
    observation_owner_rows: list[tuple[str, str]] = []
    late_start_rows: list[tuple[float, str, str]] = []
    unassigned_rows: list[tuple[str, str, Usage | None, bool]] = []
    unassigned_target_rows: list[tuple[str, Divisions | None, str]] = []
    handoff_rows: list[tuple[str, str, str]] = []
    lane_issue_rows: list[tuple[str, str, str]] = []
    stalled_rows: list[tuple[float, str, str, str, float, float]] = []
    transfer_rows: list[str] = []
    answered_uwi_rows: list[tuple[str, str]] = []
    unconfirmed_rows: list[tuple[str, str]] = []

    if assigned.plan_missing:
        unconfirmed_rows.append(("", "稼働レーンの計画を取得できない"))
    ready_by_target: dict[str, set[str]] = {}
    external_waits: dict[str, set[str]] = {}
    observation_wait: set[str] = set()
    remarks: set[str] = set()
    verify_capacity = False
    lane_rows: list[dict[str, Any]] | None = None
    for scope in progress.repositories:
        key = scope.repository.key
        if scope.problem:
            unconfirmed_rows.append((key, f"候補取得不可（{clip_text(scope.problem, 40)}）"))
            continue
        if lane_rows is None:
            lane_rows = lane_presence.resources()[0]
        observed = inspect_scope(scope, assigned, now, processing_times_at, lane_rows)
        observations, records = observed.observations, observed.reflections
        observation_wait.update(observations)
        external_waits[key] = {
            name
            for name, reason in scope.readiness.blocked_reasons.items()
            if reason in {"dependency-unmet-external", "cooldown-until"}
        } | {name for name, (_, waiting, _) in records.items() if waiting is True}
        unknown_observation = []
        missing: set[str] = set()
        unknown_start = []
        ready = observed.ready
        ready_by_target[key] = ready
        for path, _, body, entry_state, kind in scope.entries:
            if (
                kind == constants.WI_TYPE_UWI
                and entry_state == constants.WI_STATE_INBOX
                and uwi_scan.has_pending_user_post(body)
                and assigned.for_wi(key, path.name) is not True
            ):
                answered_uwi_rows.append((key, path.name))
        if observed.overruns != ((), ()):
            overruns = observed.overruns
            if overruns is None:
                unconfirmed_rows.append((key, "採用までの実測未確認"))
            else:
                overdue, unknown = overruns
                if unknown:
                    unconfirmed_rows.append((key, f"経過の起点未確認{len(unknown)}件（例 {unknown[0]}）"))
                if any(elapsed > expected * OVERRUN_MULTIPLIER for _, elapsed, expected, _, _ in overdue):
                    remarks.add("見込み超過")
                for wi, elapsed, expected, samples, fallback in overdue:
                    since = "選定確認から" if fallback else "processingから"
                    detail = f"{since}{format_elapsed(elapsed)}、採用{samples}件中央値{format_elapsed(expected)}"
                    overrun_rows.append((-elapsed, key, wi, detail))
        old_marks = {wi for target, wi in assigned.integrated_marks if target == key}
        current = {
            entry[0].name: (entry[0], entry[2])
            for entry in scope.entries
            if entry[0].name in old_marks and entry[3] in constants.WI_PROCESSABLE_STATES and entry[4] == constants.WI_TYPE_AWI
        }
        for wi in progress_evidence_lifecycle.awaiting_push(
            scope, assigned, frozenset(entry[0].name for entry in scope.entries)
        ):
            unpushed_rows.append((key, wi))
        for wi, (path, body) in sorted(current.items()):
            identity = (key, wi)
            owner = assigned.for_wi(key, wi)
            event = assigned.started.get(identity)
            reflected, waiting, _ = records.get(wi, (None, None, None))
            resume = observation_record.latest_lines(body) or ()
            mode = next((line.rstrip() for line in resume if line.strip()), "")
            if waiting is True or scope.readiness.blocked_reasons.get(wi):
                status = "待機中"
            elif (
                owner is True
                and event
                and event[1]
                and current_restart(scope.private_notes, path, body, event[0], scope.revision)
            ):
                status = "実再開を確認"
            elif wi in observations and reflected is True:
                status = "反映後の観測・採否が残る"
            elif wi in ready and mode == "- 再開区分: 再実装へ戻す":
                status = "再実装が残る"
            elif wi in ready and owner is False:
                status = "処理可能・担当なし"
            else:
                status = "現在の担当・成果を未確認"
            old_integrated_rows.append((key, wi, status))
        for wi in sorted(observations):
            reflected, waiting, available = records.get(wi, (None, None, None))
            if wi in observed.scheduled_observations or (wi not in ready and scope.readiness.blocked_reasons.get(wi)):
                waiting = True
            owner = assigned.for_wi(key, wi)
            if owner is False and not complete:
                owner = None
            status = observation_status(
                reflected=reflected,
                assigned=owner,
                waiting=waiting,
                available_since=available,
                now=now,
            )
            if status == "action":
                observation_owner_rows.append((key, wi))
            elif status == "unknown":
                unknown_observation.append(wi)
                facts = {"反映": reflected, "待機": waiting, "担当": owner, "観測可能時刻": available}
                missing.update(label for label, value in facts.items() if value is None)
        if unknown_observation:
            missing_text = "、".join(sorted(missing))
            unconfirmed_rows.append(
                (key, f"反映後観測の根拠未確認{len(unknown_observation)}件（{missing_text}、例 {unknown_observation[0]}）")
            )

        initial_time, initial_names = progress.initial_readiness.get(key, (None, frozenset()))
        for wi in sorted(ready - observations):
            identity = (key, wi)
            if assigned.for_wi(key, wi) is False:
                if (handoff := assigned.pending_handoffs.get(identity)) is not None:
                    handoff_rows.append((key, wi, handoff))
                elif identity in assigned.failed_wis:
                    handoff_rows.append((key, wi, "担当が途中で終了"))
            event = assigned.started.get(identity)
            if identity not in assigned.selection:
                continue
            started = event[1] if event is not None else None
            checked_at = event[0] if event is not None else initial_time if wi in initial_names else None
            status = start_status(
                selected=True,
                started=started,
                waiting=False,
                ready_since=checked_at,
                now=now,
            )
            if status == "action" and checked_at is not None:
                late_start_rows.append((checked_at, key, wi))
            elif status == "unknown":
                unknown_start.append(wi)
        if unknown_start:
            unconfirmed_rows.append((key, f"着手・再開の根拠未確認{len(unknown_start)}件（例 {unknown_start[0]}）"))
        unassigned = sorted(observed.unassigned)
        if unassigned:
            remarks.add("担当のいないWI")
            for wi in unassigned:
                unassigned_rows.append((key, wi, observed.usage, wi in observed.available_wis))
            if observed.available_wis:
                verify_capacity = True
        assignment = observed.assignment
        if assignment == "action":
            unassigned_target_rows.append((key, observed.divisions, min(ready)))
        elif assignment == "unknown":
            unconfirmed_rows.append((key, f"対象の稼働担当未確認（{observed.divisions.text() if observed.divisions else ''}）"))
    priority_rows, unreadable_selections = priority_publications(progress, assigned)
    for item in priority_rows:
        if item["stage"] in {"ci_failed", "awaiting_reflection", "unknown", "ready"}:
            description = PRIORITY_PUBLICATION_STAGES[item["stage"]]
            lane_issue_rows.append(
                (item["target"], f"先行公開 {item['lane']} {item['wi']}", f"{description}。{item['next_action']}")
            )
    for path in unreadable_selections:
        unconfirmed_rows.append(("", f"先行群の選定原本を確認する: {path}"))
    for key, issue in progress_evidence_lifecycle.publication_problems(progress, assigned):
        lane_issue_rows.append((key, "公開", issue))
    for key, session, issue in progress_evidence_lifecycle.verification_problems(assigned):
        lane_issue_rows.append((key, session, issue))
    for key, session, issue in progress_evidence_lifecycle.review_problems(assigned):
        lane_issue_rows.append((key, session, issue))
    for (key, session), remaining in assigned.lane_pending.items():
        raw_activity = assigned.last_activity.get(session)
        activity = progress_history.checked(partial(progress_history.read_timestamp, raw_activity, now), None)
        if activity is not None and now - activity >= WAIT_SECONDS and remaining <= external_waits.get(key, set()):
            remarks.add("遊休")
    stalled = progress_evidence_lifecycle.stalled_lanes(assigned, now, SELF_CHECK_INTERVAL_SECONDS)
    for key, session, activity, latest in stalled:
        received = {wi for owner, target, wi in assigned.receipts if owner == session and target == key}
        if received and not received.intersection(ready_by_target.get(key, ())):
            continue
        label = "停滞" if received else "遊休"
        stalled_rows.append((-(now - activity), key, session, label, now - activity, now - latest))
    if (root := find_session_temp(session_id)) is not None:
        for line in transfers(root, assigned, frozenset(row.key for row in progress.registered), now):
            if "根拠未確認" in line:
                unconfirmed_rows.append(("", line))
            else:
                transfer_rows.append(line)

    categories: dict[str, ProgressCategory] = {}

    def register(cat_key: str, items: tuple[str, ...]) -> None:
        if items:
            categories[cat_key] = ProgressCategory(cat_key, CATEGORY_LABELS[cat_key], items, clip_text(items[0]))

    register("answered_uwi", tuple(f"{target} {wi}" for target, wi in sorted(set(answered_uwi_rows))))
    register("overrun", tuple(f"{target} {wi}（{detail}）" for _, target, wi, detail in sorted(overrun_rows)))
    register("unpushed", tuple(f"{target} {wi}" for target, wi in sorted(set(unpushed_rows))))
    register("old_integrated", tuple(f"{target} {wi}（{status}）" for target, wi, status in sorted(old_integrated_rows)))
    register("observation_owner", tuple(f"{target} {wi}" for target, wi in sorted(set(observation_owner_rows))))
    register(
        "late_start",
        tuple(f"{target} {wi}（着手可能から{format_elapsed(now - stamp)}）" for stamp, target, wi in sorted(late_start_rows)),
    )
    register(
        "unassigned",
        tuple(
            f"{target} {wi}（レーン {'未確認' if usage is None else usage.text()}・"
            f"{'配分可能' if avail else '上限を使用中' if usage is not None and usage.full else '追加配分は未確定'}）"
            for target, wi, usage, avail in sorted(unassigned_rows, key=lambda row: row[:2])
        ),
    )
    register(
        "unassigned_target",
        tuple(
            f"{target}（{divisions.text() if divisions else ''}、例 {sample}）"
            for target, divisions, sample in sorted(unassigned_target_rows, key=lambda row: row[0])
        ),
    )
    register("handoff", tuple(f"{target} {wi}（{reason}）" for target, wi, reason in sorted(handoff_rows)))
    register("lane_issue", tuple(f"{target} {subject}: {issue}" for target, subject, issue in sorted(lane_issue_rows)))
    register(
        "stalled",
        tuple(
            f"{target} {session}（{label}候補、活動{format_elapsed(act)}・commit{format_elapsed(com)}）"
            for _, target, session, label, act, com in sorted(stalled_rows)
        ),
    )
    register("transfer", tuple(sorted(transfer_rows)))
    register(
        "unconfirmed",
        tuple(f"{target}: {summary}" if target else summary for target, summary in sorted(set(unconfirmed_rows))),
    )
    return categories, assigned, observation_wait, remarks, verify_capacity
