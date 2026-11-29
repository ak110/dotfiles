"""長時間の作業で、取得済みの根拠と残工程の照合を主体ごとに一定間隔で促す。  pyfltr: allow-comment"""

from __future__ import annotations

import math
import os
import pathlib
import time
from typing import TYPE_CHECKING, Literal

from agent_toolkit._common import process_loop_session
from agent_toolkit._common.delegated_session import is_delegated
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.session_state import read_state, update_state
from agent_toolkit._hooks import notice as _notice
from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._atk import lane_cleanup, lane_records

if TYPE_CHECKING:
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot

SELF_CHECK_INTERVAL_SECONDS = 30 * 60
STATE_KEY = "progress_self_check"
SOURCE = "progress-self-check"
_ORPHAN_KEEP_NOTICE_SECONDS = 24 * 60 * 60

_llm_notice = _notice_formatter(SOURCE)

_SELF_CHECK_NOTICE_BODY = (
    "通知の時刻は点検の結果ではない。"
    "`main-reporting.md`「進捗点検」に従って、取得済みの完成条件の根拠と残工程を照合してください。"
    "差がある時だけ既存の記録を更新し、未達と処置を報告してください。"
)
_DELEGATED_NOTICE_BODY = (
    "取得済みの完成条件の根拠と残工程を照合してください。"
    "差・未達があれば既存の引き継ぎ記録を更新し、委譲元の判断が必要な差は直上へ通知してください。"
)


type CheckStatus = Literal["clear", "waiting", "unknown", "action"]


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


def _format_elapsed(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}分"
    hours, rest = divmod(minutes, 60)
    return f"{hours}時間{rest}分" if rest else f"{hours}時間"


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _submitted_at(name: str) -> float | None:
    from datetime import datetime  # pylint: disable=import-outside-toplevel

    from agent_toolkit._common.wi_layout import DATED_NAME  # pylint: disable=import-outside-toplevel

    if not DATED_NAME.fullmatch(name):
        return None
    try:
        return datetime.strptime(name[:15], "%Y%m%d-%H%M%S").timestamp()
    except ValueError, OSError, OverflowError:
        return None


def _start_ages(late: list[tuple[str, float]], now: float) -> str:
    def ages(label: str, times: list[tuple[float, str]]) -> str:
        oldest = sorted(times)[:3]
        examples = "、".join(name for _, name in oldest)
        return f"{label}{len(times)}件・最長{_format_elapsed(now - oldest[0][0])}: {examples}"

    ready = ages("着手可能", [(stamp, name) for name, stamp in late])
    submissions = [(stamp, name) for name, _ in late if (stamp := _submitted_at(name)) is not None and stamp <= now]
    if not submissions:
        return f"{ready}、投入時刻未確認"
    return f"{ready}、{ages('投入', submissions)}（ファイル名の時刻）"


def _point_text(session_id: str, progress: ProgressWiSnapshot, now: float, state: dict) -> str:
    from datetime import datetime  # pylint: disable=import-outside-toplevel

    from agent_toolkit._atk.wi.listing import recorded_observation_wis  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks import progress_evidence  # pylint: disable=import-outside-toplevel

    assigned = progress_evidence.assignments(session_id, progress, state, now)
    complete = assigned.complete and progress.new_wis is not None
    details: list[str] = []
    for scope in progress.repositories:
        key = scope.repository.key
        selected_observations = frozenset(name for target, name in assigned.observation_only if target == key)
        observations = frozenset(recorded_observation_wis(scope, selected=selected_observations))
        records = progress_evidence.read_reflections(scope, observations, now)
        unknown_observation = []
        missing: set[str] = set()
        late_start = []
        unknown_start = []
        ready = {entry[0].name for entry in scope.candidates if entry[0].name in scope.readiness.ready}
        for wi in sorted(observations):
            reflected, waiting, available = records.get(wi, (None, None, None))
            if wi not in ready and scope.readiness.blocked_reasons.get(wi):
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
                details.append(f"{key} {wi}: 反映後観測の担当なし")
            elif status == "unknown":
                unknown_observation.append(wi)
                facts = {"反映": reflected, "待機": waiting, "担当": owner, "観測可能時刻": available}
                missing.update(label for label, value in facts.items() if value is None)
        if unknown_observation:
            details.append(
                f"{key}: 反映後観測の根拠未確認{len(unknown_observation)}件"
                f"（未確認: {'、'.join(sorted(missing))}、例 {unknown_observation[0]}）"
            )

        initial_time, initial_names = progress.initial_readiness.get(key, (None, frozenset()))
        for wi in sorted(ready - observations):
            identity = (key, wi)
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
                late_start.append((wi, checked_at))
            elif status == "unknown":
                unknown_start.append(wi)
        if late_start:
            details.append(f"{key}: 着手・再開待ち{len(late_start)}件（{_start_ages(late_start, now)}）")
        if unknown_start:
            details.append(f"{key}: 着手・再開の根拠未確認{len(unknown_start)}件（例 {unknown_start[0]}）")
        assignment = assignment_status(
            processable_count=len(ready),
            assigned=True if key in assigned.targets else False if complete and key not in assigned.uncertain else None,
        )
        if assignment == "action":
            details.append(f"{key}: 対象担当なし（処理可能{len(ready)}件、例 {min(ready)}）")
        elif assignment == "unknown":
            details.append(f"{key}: 対象の稼働担当未確認（処理可能{len(ready)}件）")
    if not details:
        return ""
    checked = datetime.fromtimestamp(now).strftime("%m-%d %H:%M")
    return (
        f"\n対象別の進行点検（{checked}、{len(progress.repositories)}対象）: "
        + "。\n".join(details)
        + "。 観測は`process-wi-observation.md`へ、担当・着手は選定と実受領の照合へ戻る。"
    )


def _new_wi_text(
    session_id: str,
    recipient: str,
    now: float | None = None,
    state: dict | None = None,
    *,
    include_current: bool = True,
) -> tuple[str, str | None]:
    from agent_toolkit._atk.wi.listing import progress_wi_snapshot  # pylint: disable=import-outside-toplevel

    try:
        progress = progress_wi_snapshot(session_id, track_merges=True, include_current=include_current)
    except ActionableError as error:
        return f"新着WIは未確認。対象別の進行も未確認。{error.message}", None
    except (Exception, SystemExit) as error:  # pylint: disable=broad-exception-caught
        return (
            f"新着WIは未確認（{type(error).__name__}）。対象別の進行も未確認。`atk wi list`で確かめてください。",
            None,
        )
    if progress is None:
        return "新着WIは未確認（候補取得なし）。対象別の進行も未確認。", None
    try:
        point_text = (
            _point_text(
                session_id, progress, time.time() if now is None else now, read_state(session_id) if state is None else state
            )
            if include_current
            else ""
        )
    except (Exception, SystemExit) as error:  # pylint: disable=broad-exception-caught
        point_text = f"対象別の進行は未確認（{type(error).__name__}）。"
    if (rows := progress.new_wis) is None:
        text = f"新着WIは未確認（{progress.baseline_error or '開始時集合なし'}）。"
        return text + point_text, None
    tracked = [row for row in rows if row.merge_pending == "processing"]
    text, snapshot = _notice.new_wi_preview(session_id, recipient, [row for row in rows if row.merge_pending != "processing"])
    if tracked:
        text += " 取り込み結果待ち（再割当不要）: " + "、".join(row.filename for row in tracked) + "。"
    return text + point_text, snapshot


def _orphan_worktree_notice(cwd: object, now: float) -> str:
    if not isinstance(cwd, str) or not pathlib.Path(cwd).is_absolute():
        return ""
    try:
        repo = lane_cleanup.repository_at(pathlib.Path(cwd))
        if repo is None:
            return ""
        resources = lane_records.list_resources()
        if resources["errors"]:
            raise ValueError(resources["errors"][0]["reason"])
        rows = lane_cleanup.classify_orphans(repo, resources["records"], caller=pathlib.Path(cwd), now=now)
    except lane_records.record_errors() as error:
        detail = " ".join(str(error).split())[:180]
        return (
            f"\n登録外worktreeの一覧を取得できない（{type(error).__name__}: {detail}）。"
            "`atk lane delete --list --repo <統合先worktree>`で診断を確認する。"
        )
    removable = [row["worktree"] for row in rows if row["worktree"] and row["removable"]]
    retained = [
        f"{row['worktree']}（{' '.join(row['reason'].split())}）"
        for row in rows
        if row["worktree"]
        and row["reason"]
        and row["age_seconds"] is not None
        and row["age_seconds"] > _ORPHAN_KEEP_NOTICE_SECONDS
    ]
    lines = []
    if removable:
        lines.append(
            f"回収可能な登録外worktree {len(removable)}件: {'、'.join(removable)}。"
            "`atk lane delete --repo <統合先worktree>`で回収する。"
        )
    if retained:
        lines.append(
            f"24時間を過ぎた保持候補 {len(retained)}件: {'、'.join(retained)}。"
            "`process-wi-lane-resources.md`「レーンworktreeの扱い」手順2で理由と内容を調べ、回収か保持かを決める。"
        )
    return "".join(f"\n{line}" for line in lines)


def claim_notice(payload: dict, *, now: float | None = None, periodic_recheck: bool = False) -> str | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    agent_id = resolve_hook_agent_id(payload)
    current_time = time.time() if now is None else now
    elapsed: float | None = None
    since_notice: float | None = None
    context: dict = {}

    def update(state: dict) -> dict | None:
        nonlocal elapsed, since_notice, context
        entries = state.get(STATE_KEY)
        entries = dict(entries) if isinstance(entries, dict) else {}
        entry = entries.get(agent_id)
        entry = dict(entry) if isinstance(entry, dict) else {}
        started_at = _number(entry.get("started_at"))
        if started_at is None:
            entries[agent_id] = {"started_at": current_time, "last_notified_at": current_time}
            state[STATE_KEY] = entries
            return state
        previous = _number(entry.get("last_notified_at"))
        previous = started_at if previous is None else previous
        if current_time - previous < SELF_CHECK_INTERVAL_SECONDS - (60 if periodic_recheck else 0):
            return None
        context = state
        elapsed = current_time - started_at
        if previous > started_at:
            since_notice = current_time - previous
        entries[agent_id] = {"started_at": started_at, "last_notified_at": current_time}
        state[STATE_KEY] = entries
        return state

    if not update_state(session_id, update) or elapsed is None:
        return None
    elapsed_text = (
        f"この主体の初回観測から{_format_elapsed(elapsed)}たった。"
        if elapsed >= 0
        else "初回観測の保存時刻が通知生成時刻より後にあるため、経過時間は不明。"
    )
    main_agent = is_main_agent_context(payload)
    parent_notice = main_agent and not is_delegated(os.environ)
    instruction = _SELF_CHECK_NOTICE_BODY if parent_notice else _DELEGATED_NOTICE_BODY
    previous_text = f"前回の通知から{_format_elapsed(since_notice)}たった。" if since_notice is not None else ""
    is_process_loop = main_agent and process_loop_session.is_identified_process_loop_session(session_id, os.environ)
    new_wis, wi_snapshot = (
        _new_wi_text(session_id, agent_id, current_time, context, include_current=parent_notice)
        if is_process_loop
        else ("", None)
    )
    orphans = _orphan_worktree_notice(payload.get("cwd"), current_time) if parent_notice else ""
    phase_instruction = "\n工程の所要と手続きの反復はprocess-loop.mdの30分点検で確かめてください。" if is_process_loop else ""
    text = _llm_notice(elapsed_text + previous_text + new_wis + instruction + phase_instruction + orphans, tag="notice")
    if text and wi_snapshot is not None:
        _notice.stage_new_wi_preview(text, session_id, agent_id, wi_snapshot)
    return text or None
