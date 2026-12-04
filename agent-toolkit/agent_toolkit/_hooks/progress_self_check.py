"""長時間の作業で、取得済みの根拠と残工程の照合を主体ごとに一定間隔で促す。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import math
import os
import pathlib
import time
import uuid
from typing import TYPE_CHECKING

from agent_toolkit._agents_server.progress_findings import (
    SELF_CHECK_INTERVAL_SECONDS,
    WAIT_SECONDS,
    CheckStatus,
    ProgressCategory,
    assignment_status,
    classify_new_wis,
    clip_text,
    collect_progress_findings,
    current_restart,
    format_elapsed,
    observation_status,
    start_status,
    time_overruns,
    transfer_status,
    transfers,
)
from agent_toolkit._common import display_time, process_loop_session
from agent_toolkit._common.delegated_session import is_delegated
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.session_state import PROCESS_WI_STATE_KEY, read_state, update_state
from agent_toolkit._hooks import notice as _notice
from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.message_format import llm_notice
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._atk import lane_cleanup, lane_records, status_resources
lazy from agent_toolkit._common import markdown_headings
lazy from agent_toolkit._common.progress_service_load import claim_service_load_notice
lazy from agent_toolkit._hooks import work_contract
lazy from agent_toolkit._hooks.delivered_repost_gate import deferred_throughput_notice
lazy from agent_toolkit._hooks.notice_render import new_wi_progress, progress_self_check
lazy from agent_toolkit._hooks.notice_text import (
    PROGRESS_SELF_CHECK_DELEGATED,
    PROGRESS_SELF_CHECK_MAIN,
    PROGRESS_SELF_CHECK_RECORDS,
)

if TYPE_CHECKING:
    from agent_toolkit._agents_server import progress_evidence
    from agent_toolkit._atk.wi.formatters import NewWorkItem
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot

__all__ = [
    "SELF_CHECK_INTERVAL_SECONDS",
    "STATE_KEY",
    "SOURCE",
    "CheckStatus",
    "ProgressCategory",
    "assignment_status",
    "claim_notice",
    "collect_progress_findings",
    "current_restart",
    "observation_status",
    "start_status",
    "time_overruns",
    "transfer_status",
    "transfers",
]

STATE_KEY = "progress_self_check"
SOURCE = "progress-self-check"
_RESERVATION_SECONDS = 120
# 背景の`atk agents wait`は保持期間1hで1740秒（30分の60秒前）に返る。その完了通知で始まるターンを期日に含める。
_WAIT_RETURN_TOLERANCE_SECONDS = 60
_ORPHAN_KEEP_NOTICE_SECONDS = 24 * 60 * 60

_llm_notice = _notice_formatter(SOURCE)

_THROUGHPUT_WINDOW = 3 * 60 * 60
_TARGET_CHECK_INTERVAL = 60 * 60
_INITIAL_TARGET = 30
_TARGET_INCREASE = 1.2
_TARGET_STREAK = 2
_QUEUE_MULTIPLIER = 3
_CPU_MULTIPLIER = 2
_DETAIL_COMMAND = "atk run-script progress-check-detail"


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _throughput_history(
    notes: pathlib.Path, now: float, revision: str = "HEAD"
) -> tuple[dict[str, int], dict[str, int]] | None:
    from functools import partial  # pylint: disable=import-outside-toplevel

    from agent_toolkit._agents_server.progress_history import checked  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common.wi_layout import DATED_NAME  # pylint: disable=import-outside-toplevel
    from agent_toolkit._git import command as git  # pylint: disable=import-outside-toplevel

    history = checked(
        partial(
            git.run,
            [
                "log",
                f"--since=@{math.floor(now - _THROUGHPUT_WINDOW)}",
                f"--until=@{math.floor(now)}",
                "--max-count=257",
                "--format=%x1e%ct%x00%s",
                "--name-status",
                "--no-renames",
                "-z",
                "--diff-filter=AM",
                revision,
                "--",
            ],
            cwd=notes,
            capture_output=True,
            text=True,
            timeout=2.0,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            recover_stale_lock=False,
        ),
        None,
    )
    if history is None or history.returncode or len(history.stdout) > 512 * 1024 or history.stdout.count("\x1e") > 256:
        return None
    additions: dict[str, int] = {}
    adoptions: dict[str, int] = {}
    for block in history.stdout.split("\x1e")[1:]:
        timestamp, _, message = block.partition("\0")
        title, _, paths = message.partition("\0")
        fields = paths.strip("\n\0").split("\0") if paths.strip("\n\0") else []
        if not timestamp.isdecimal() or len(fields) % 2:
            return None
        stamp = int(timestamp)
        for change, raw in zip(fields[::2], fields[1::2], strict=True):
            name = pathlib.PurePosixPath(raw).name
            if not DATED_NAME.fullmatch(name) or raw != f"{name[:4]}/{name[4:6]}/{name}":
                continue
            if change == "A":
                additions[name] = min(stamp, additions.get(name, stamp))
            elif change == "M" and title.startswith("chore: process ") and title.endswith(" (adopted)"):
                adoptions[name] = max(stamp, adoptions.get(name, stamp))
    return additions, adoptions


def _load_pressure() -> tuple[float, int] | None:
    try:
        return os.getloadavg()[0], len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    except AttributeError, OSError:
        return None


def _backlog_sample(records: list[dict], now: float) -> tuple[int, int] | None:
    from re import search  # pylint: disable=import-outside-toplevel

    boundary = now - _TARGET_CHECK_INTERVAL
    for record in sorted(records, key=lambda row: abs(row["time"] - boundary)):
        if abs(record["time"] - boundary) > 120:
            break
        if match := search(r"処理可能の残り(\d+)件$", record["figures"]):
            return record["time"], int(match[1])
    return None


def _initial_target_pending(records: list[dict], previous: float | None) -> bool:
    return previous is None or any(row["time"] == int(previous) and row.get("initial_target_pending") for row in records)


def _throughput_target(
    records: list[dict], now: float, observed: int | None, *, previous: float | None = None
) -> tuple[str, str] | None:
    evaluations = [row for row in records if row["target"] and row["time"] <= now]
    if not evaluations and not _initial_target_pending(records, previous):
        return "3時間目標: 過去の評価を取得できないため未確認。", "未確認"
    goal, prior = _INITIAL_TARGET, _INITIAL_TARGET
    if evaluations:
        goal, prior = (int(value) for value in evaluations[-1]["target"][:2])
    last = evaluations[-_TARGET_STREAK:]
    if len(last) == _TARGET_STREAK and all(int(row["target"][0]) == goal for row in last):
        if all(row["target"][3] == "達成" for row in last):
            prior, goal = goal, math.ceil(goal * _TARGET_INCREASE)
        elif (
            goal > prior
            and all(row["target"][3] == "未達" and row["actions"] for row in last)
            and last[-1]["actions"] - last[0]["actions"]
        ):
            goal = prior
    if evaluations and now - evaluations[-1]["time"] < _TARGET_CHECK_INTERVAL:
        if goal != int(evaluations[-1]["target"][0]):
            return f"次回の3時間目標: {goal}件（前値{prior}件）。", "評価間"
        return None
    verdict = "未確認" if observed is None else "達成" if observed >= goal else "未達"
    actual = "未確認" if observed is None else str(observed)
    return f"3時間目標: {goal}件、前値{prior}件、実績{actual}件、{verdict}。", verdict


def _throughput_text(
    progress: ProgressWiSnapshot,
    assigned: progress_evidence.Assignments,
    observation_wait: set[str],
    now: float,
    previous: float | None,
    remarks: set[str],
    records: list[dict],
) -> str:
    from collections import defaultdict  # pylint: disable=import-outside-toplevel
    from functools import partial  # pylint: disable=import-outside-toplevel

    from agent_toolkit._agents_server.progress_history import checked, read_timestamp  # pylint: disable=import-outside-toplevel

    cutoff = previous if previous is not None and 0 <= previous < now else now - SELF_CHECK_INTERVAL_SECONDS
    scopes: dict[tuple[pathlib.Path, str], set[str]] = defaultdict(set)
    good = [scope for scope in progress.repositories if scope.problem is None]
    for scope in good:
        scopes[scope.private_notes, scope.revision or "HEAD"].update(path.name for path, *_ in scope.entries)
    ready = {path.name for scope in good for path, *_ in scope.candidates}
    active = {session for _, session in assigned.lane_worktrees}
    additions: dict[str, int] = {}
    adopted: dict[str, int] = {}
    queue_complete = len(good) == len(progress.registered) and (progress.revision is not None or not progress.unconfirmed)
    complete = queue_complete
    for (notes, revision), names in scopes.items():
        history = _throughput_history(notes, now, revision)
        if history is None:
            complete = False
            continue
        for observed, collected in zip(history, (additions, adopted), strict=True):
            collected.update({name: stamp for name, stamp in observed.items() if name in names})
    integrated = {name: stamp for (_, name), stamp in assigned.integration_times.items() if name in observation_wait}
    handoffs = [checked(partial(read_timestamp, stamp, now), None) for stamp in assigned.handoffs.values()]
    recent_handoffs = sum(stamp is not None and now - _TARGET_CHECK_INTERVAL < stamp <= now for stamp in handoffs)
    if active and assigned.complete and recent_handoffs >= len(active):
        remarks.add("交代の多発")
    failures = sum(cutoff < stamp <= now for stamp in assigned.review_failures.values())
    handoff_count = sum(stamp is not None and cutoff < stamp <= now for stamp in handoffs)

    def count(values: dict[str, int] | dict[str, float]) -> int:
        return sum(cutoff < stamp <= now for stamp in values.values())

    def suffix(n: int, known: bool) -> str:
        return f"{n}件" if known else f"未確認（確認分{n}件）"

    figures = (
        f"adopted {suffix(count(adopted), complete)}、"
        f"統合済み（観測待ち）{suffix(count(integrated), assigned.complete and queue_complete)}、"
        f"新規{suffix(count(additions), complete)}、処理可能の残り{suffix(len(ready), queue_complete)}"
    )
    if (queue := status_resources.queue_pressure(now)) is not None:
        slots, waiting, longest = queue
        queue_text = f"検証枠の待ち{waiting}件（{slots}枠、最大{format_elapsed(longest)}）"
        if waiting >= slots * _QUEUE_MULTIPLIER or longest >= WAIT_SECONDS:
            remarks.add("検証枠の飽和")
    else:
        queue_text = "検証枠の待ち未確認"
    if (load := _load_pressure()) is not None:
        average, cores = load
        cpu_text = f"CPUの1分load {average:.2f}（{cores}コア）"
        if average >= cores * _CPU_MULTIPLIER:
            remarks.add("CPUの飽和")
    else:
        cpu_text = "CPUの1分load未確認"
    if complete and (earlier := _backlog_sample(records, now)) is not None:
        at, remaining = earlier
        if len(ready) - sum(at < stamp <= now for stamp in additions.values()) >= remaining and ready:
            remarks.add("残りが減らない")
    output_three_hours = sum(now - _THROUGHPUT_WINDOW < stamp <= now for stamp in (adopted | integrated).values())
    target = _throughput_target(records, now, output_three_hours if complete and assigned.complete else None, previous=previous)
    if target and target[1] == "未達":
        remarks.add("停滞")
    target_text = "\n" + target[0] if target else ""
    backlog_text = (
        f"\n点検時刻: {int(now)}。"
        "\n点検の契約は`agent-toolkit:process-wi/references/orchestration.md`。"
        "最初の報告に4件数と律速の値を入れ、該当時は打ち手を記す。"
    )
    triggers = f"\n要打ち手: {'、'.join(sorted(remarks))}。" if remarks else ""
    return (
        f"\nWI処理量: {figures}。区間{format_elapsed(now - cutoff)}。"
        f"\n律速の観測: {queue_text}、{cpu_text}、交代{suffix(handoff_count, assigned.complete)}、"
        f"実行レビュー2回目以降の不合格{suffix(failures, assigned.complete and not assigned.review_history_missing)}。"
        f"{backlog_text}{target_text}{triggers}"
    )


def _point_text(
    session_id: str,
    progress: ProgressWiSnapshot,
    now: float,
    state: dict,
    *,
    previous: float | None = None,
    transcript_records: list[dict] | None = None,
) -> str:
    categories, assigned, observation_wait, remarks, verify_capacity = collect_progress_findings(
        session_id, progress, now, state
    )
    throughput = _throughput_text(progress, assigned, observation_wait, now, previous, remarks, transcript_records or [])
    if assigned.unassigned_sessions:
        throughput += f"\nWIの担当を特定できなかった稼働中の委譲先: {assigned.unassigned_sessions}件。"
    categories.pop("answered_uwi", None)
    if not categories and not verify_capacity:
        return throughput
    lines = [f"[{cat.key}] {cat.label}: {len(cat.items)}件（例 {cat.representative}）" for cat in categories.values()]
    if verify_capacity:
        lines.append(_verification_capacity())
    checked = display_time.format_display_time(now)
    return (
        throughput
        + f"\n進行点検（{checked}、{len(progress.repositories)}対象）:\n"
        + "\n".join(lines)
        + f"\n詳細照会: `{_DETAIL_COMMAND} -- --session-id {session_id}`（種類指定は `--category <種類>`）。"
    )


def _verification_capacity() -> str:
    from pyfltr.command import execution_slot  # pylint: disable=import-outside-toplevel

    try:
        total = execution_slot.slot_count()
        occupied = sum(owner.is_alive() for owner in execution_slot.read_owners())
    except OSError, ValueError:
        occupied, total = 0, 0
    if total and occupied == total:
        return f"共有検証枠は全{total}枠の保持を確認。枠を使わない作業を進められるか確かめる"
    return "共有検証枠の空き・個別の待機は未確認。枠を使わない作業と分けて確かめる"


def _progress_diagnostic(reason: str, session_id: str) -> str:
    if len(reason) <= 180:
        return reason
    return f"{clip_text(reason, 180)}。全文は `{_DETAIL_COMMAND} -- --session-id {session_id}` で確認する。"


def _new_wi_text(
    session_id: str,
    recipient: str,
    now: float | None = None,
    state: dict | None = None,
    *,
    include_current: bool = True,
    transcript_path: object = None,
) -> tuple[str, str, str | None]:
    from agent_toolkit._atk.wi.listing import progress_wi_snapshot  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks.delivered_repost_gate import (  # pylint: disable=import-outside-toplevel
        throughput_records,
        unavailable_throughput,
    )

    now = time.time() if now is None else now
    unavailable = unavailable_throughput(now) if include_current else ""
    context: dict = {}
    previous: float | None = None
    records: list[dict] = []
    try:
        if include_current:
            context = read_state(session_id) if state is None else state
            entries = context.get(STATE_KEY)
            entry = entries.get(recipient) if isinstance(entries, dict) else None
            previous = _number(entry.get("last_notified_at")) if isinstance(entry, dict) else None
            if isinstance(entry, dict) and previous == _number(entry.get("started_at")):
                previous = None
            records = throughput_records(transcript_path)
            if not any(row["target"] for row in records) and _initial_target_pending(records, previous):
                unavailable = unavailable_throughput(now, initial_target_pending=True)
        progress = progress_wi_snapshot(session_id, track_merges=True, include_current=include_current)
    except ActionableError as error:
        reason = _progress_diagnostic(error.message, session_id)
        return f"新着WIは未確認。対象別の進行も未確認。{reason}" + unavailable, "", None
    except (Exception, SystemExit) as error:  # pylint: disable=broad-exception-caught
        return (
            f"新着WIは未確認（{type(error).__name__}）。対象別の進行も未確認。`atk wi list`で確かめてください。" + unavailable,
            "",
            None,
        )
    if progress is None:
        return "新着WIは未確認（候補取得なし）。対象別の進行も未確認。" + unavailable, "", None
    try:
        point_text = (
            _point_text(session_id, progress, now, context, previous=previous, transcript_records=records)
            if include_current
            else ""
        )
    except ActionableError as error:
        point_text = f"対象別の進行は未確認。{_progress_diagnostic(error.message, session_id)}" + unavailable
    except (Exception, SystemExit) as error:  # pylint: disable=broad-exception-caught
        point_text = f"対象別の進行は未確認（{type(error).__name__}）。" + unavailable
    freshness = "\n" + progress.freshness if progress.revision or progress.unconfirmed else ""
    if (rows := progress.new_wis) is None:
        reason = _progress_diagnostic(progress.baseline_error or "開始時集合なし", session_id)
        text = f"新着WIは未確認（{reason}）。"
        return text + freshness + point_text, "", None
    pending_merges, regular, tracked = classify_new_wis(rows)
    parts: list[str] = []
    if pending_merges:
        names = "、".join(row.filename for row in pending_merges)
        parts.append(
            f"取り込み前のマージ用AWI {len(pending_merges)}件: {names}"
            "（統合だけで成果が届くため最初に取り込む。レーンの空き待ち・レーン数の上限・新しい割当の一時停止の対象外）。"
        )
    confirmed = "new_wi" not in progress.unconfirmed
    delta = _notice.new_wi_delta(context, recipient, [row.filename for row in regular], confirmed=confirmed)
    if regular or confirmed:
        detail = f"{_DETAIL_COMMAND} -- --session-id {session_id} --category new_wi" if delta.show_details else None
        parts.append(
            new_wi_progress(
                count=len(regular),
                confirmed=confirmed,
                example=delta.example,
                detail_command=detail,
            )
        )
    if tracked:
        if len(tracked) == 1:
            parts.append(f"取り込み結果待ち（再割当不要）: {tracked[0].filename}。")
        else:
            parts.append(
                f"取り込み結果待ち（再割当不要）: {len(tracked)}件（例 {tracked[0].filename}。"
                f"全件: `{_DETAIL_COMMAND} -- --session-id {session_id} --category tracked_merge`）。"
            )
    from agent_toolkit._agents_server.progress_findings import CATEGORY_LABELS  # pylint: disable=import-outside-toplevel

    for key, reasons in progress.unconfirmed.items():
        parts.append(f"{CATEGORY_LABELS[key]}は未確認（例 {clip_text(reasons[0])}）。")
    if progress.unconfirmed and _DETAIL_COMMAND not in point_text:
        parts.append(f"詳しくは `{_DETAIL_COMMAND} -- --session-id {session_id}` で確認する。")
    return " ".join(parts) + freshness + point_text, _answered_wi_text(session_id, rows, process_loop=True), delta.snapshot


def _answered_wi_text(session_id: str, rows: tuple[NewWorkItem, ...], *, process_loop: bool) -> str:
    answered = [row.filename for row in rows if row.answered_inbox]
    if not answered:
        return ""
    action = (
        "`agent-toolkit:process-wi/references/orchestration.md`から追加へ進む。"
        if process_loop
        else "処理中の主題を保留していた回答はこの回で反映し、それ以外はユーザーから要望がなければ次回に残す。"
    )
    return (
        f"\n[answered_uwi] 回答済みで未着手のUWI: {len(answered)}件（例 {answered[0]}）。"
        f"全件: `{_DETAIL_COMMAND} -- --session-id {session_id} --category answered_uwi`。"
        "`agent-toolkit:manage-wi/references/answer-transitions.md`「回答後の状態遷移」と"
        "`agent-toolkit:process-wi/references/orchestration.md`を使う。"
        f"{action}\n"
    )


def answered_wi_notice(session_id: str, *, process_loop: bool) -> str:
    from agent_toolkit._atk.wi.listing import progress_new_wis  # pylint: disable=import-outside-toplevel

    if not process_loop and not read_state(session_id).get(PROCESS_WI_STATE_KEY):
        return ""
    try:
        rows = progress_new_wis(session_id)
    except (Exception, SystemExit) as error:  # pylint: disable=broad-exception-caught
        return (
            f"\n回答済みで未着手のUWIは未確認（{type(error).__name__}）。"
            "`atk wi list --configured-repos --type=uwi --state=inbox --answered=yes`で確認する。\n"
        )
    return _answered_wi_text(session_id, rows or (), process_loop=process_loop)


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
        detail = clip_text(str(error))
        return (
            f"\n登録外worktreeの一覧を取得できない（{type(error).__name__}: {detail}）。"
            "`atk lane delete --list --repo <統合先worktree>`で診断を確認する。"
        )
    removable = sum(bool(row["worktree"] and row["removable"]) for row in rows)
    retained = sum(
        1
        for row in rows
        if row["worktree"]
        and not row["removable"]
        and row["reason"]
        and row["age_seconds"] is not None
        and row["age_seconds"] > _ORPHAN_KEEP_NOTICE_SECONDS
    )
    lines = []
    if removable:
        lines.append(f"回収可能な登録外worktree {removable}件。")
    if retained:
        lines.append(f"24時間を過ぎた保持候補 {retained}件。")
    if not lines:
        return ""
    lines.append("`atk lane delete --list --repo <統合先worktree>`でパスと理由を確認する。")
    return "".join(f"\n{line}" for line in lines)


def report_notice(payload: dict) -> str:
    from agent_toolkit._atk import progress_report  # pylint: disable=import-outside-toplevel

    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not is_main_agent_context(payload):
        return ""
    body = progress_report.due_notice(session_id, time.time())
    return llm_notice(body, "progress-report", tag="notice") if body else ""


def _contract_notice(session_id: str, *, include_corrections: bool) -> str:
    path = work_contract.record_path(session_id)
    paths = work_contract.owned_contract_paths(session_id)
    texts = []
    for candidate in ([path] if path is not None else []) + sorted(paths - {path}):
        check_corrections = include_corrections and candidate == path
        try:
            body = candidate.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            if check_corrections:
                texts.append(f"\n未処理の是正は未確認。作業契約を読み直す: {path}\n")
            continue
        if warning := work_contract.length_notice(candidate, body):
            texts.append(f"\n{warning}")
        if check_corrections:
            texts.append(_corrections_notice(body, candidate))
    return "".join(texts)


def _corrections_notice(body: str, path: pathlib.Path) -> str:
    section = markdown_headings.last_h2_section_lines(body, "完遂事項") or ()
    lines = markdown_headings.without_literal_blocks("\n".join(section)).splitlines()
    prefix = "- 未処理の是正: "
    pending = sum(bool(line.startswith(prefix) and line.removeprefix(prefix).strip()) for line in lines)
    if not pending:
        return ""
    return f"\n未処理の是正 {pending}件。作業契約の「完遂事項」で確かめる: {path}\n"


def claim_notice(payload: dict, *, now: float | None = None, wait_return: bool = False) -> str | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    agent_id = resolve_hook_agent_id(payload)
    current_time = time.time() if now is None else now
    elapsed: float | None = None
    since_notice: float | None = None
    context: dict = {}
    reservation = ""

    def update(state: dict) -> dict | None:
        nonlocal elapsed, since_notice, context, reservation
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
        checked = _number(entry.get("last_checked_at"))
        if current_time - max(previous, checked if checked is not None else previous) < (
            SELF_CHECK_INTERVAL_SECONDS - (_WAIT_RETURN_TOLERANCE_SECONDS if wait_return else 0)
        ):
            return None
        held_at = _number(entry.get("reserved_at"))
        if held_at is not None and held_at <= current_time < held_at + _RESERVATION_SECONDS:
            return None
        context = state.copy()
        elapsed = current_time - started_at
        if previous > started_at:
            since_notice = current_time - previous
        reservation = uuid.uuid4().hex
        entries[agent_id] = {**entry, "reservation": reservation, "reserved_at": current_time}
        state[STATE_KEY] = entries
        return state

    if not update_state(session_id, update) or elapsed is None:
        return None
    try:
        text = _render_notice(payload, session_id, agent_id, current_time, elapsed, since_notice, context)
    except Exception:
        finish_notice(session_id, agent_id, reservation, delivered=False)
        raise
    if not text:
        finish_notice(session_id, agent_id, reservation, delivered=False, checked=True)
        return None
    _notice.stage_delivery(text, session_id, STATE_KEY, agent_id, reservation, effect="progress")
    return "\n".join(filter(None, (text, deferred_throughput_notice(payload))))


def finish_notice(session_id: str, agent_id: str, reservation: str, *, delivered: bool, checked: bool = False) -> None:
    matched = False

    def update(state: dict) -> dict | None:
        nonlocal matched
        entries = state.get(STATE_KEY)
        entry = entries.get(agent_id) if isinstance(entries, dict) else None
        if not isinstance(entry, dict) or entry.get("reservation") != reservation:
            return None
        matched = True
        reserved_at = entry.pop("reserved_at", None)
        entry.pop("reservation", None)
        if reserved_at is not None and delivered:
            entry["last_notified_at"] = reserved_at
        elif reserved_at is not None and checked:
            entry["last_checked_at"] = reserved_at
        return state

    if not update_state(session_id, update) and matched and delivered:
        raise OSError("進捗点検の送達を記録できない")


def _render_notice(
    payload: dict,
    session_id: str,
    agent_id: str,
    current_time: float,
    elapsed: float,
    since_notice: float | None,
    context: dict,
) -> str:
    main_agent = is_main_agent_context(payload)
    parent_notice = main_agent and not is_delegated(os.environ)
    instruction = PROGRESS_SELF_CHECK_MAIN if parent_notice else PROGRESS_SELF_CHECK_DELEGATED
    is_process_loop = parent_notice and process_loop_session.is_identified_process_loop_session(session_id, os.environ)
    new_wis, answered, snapshot = "", "", None
    if is_process_loop:
        new_wis, answered, snapshot = _new_wi_text(
            session_id,
            agent_id,
            current_time,
            context,
            include_current=parent_notice,
            transcript_path=payload.get("transcript_path"),
        )
    elif parent_notice:
        answered = answered_wi_notice(session_id, process_loop=False)
    orphans = _orphan_worktree_notice(payload.get("cwd"), current_time) if parent_notice else ""
    load = claim_service_load_notice(session_id, now=current_time) if parent_notice and is_process_loop else ""
    contract = _contract_notice(session_id, include_corrections=is_process_loop) if agent_id == MAIN_AGENT_ID else ""
    substance = contract + new_wis + instruction + PROGRESS_SELF_CHECK_RECORDS + orphans + load
    identity = f"{current_time}\n{substance}{answered}" if answered else substance
    if snapshot is not None:
        identity = json.dumps((identity, snapshot), ensure_ascii=False)
    with _notice.notice_cycle(session_id, "progress_self_check", agent_id):
        text = _llm_notice(
            progress_self_check(
                elapsed=format_elapsed(elapsed) if elapsed >= 0 else None,
                previous=format_elapsed(since_notice) if since_notice is not None else None,
                substance=substance,
                answered=answered,
            ),
            tag="notice",
            repeat_identity=identity,
        )
    if snapshot is not None:
        _notice.stage_new_wi_snapshot(text, session_id, agent_id, snapshot)
    return text
