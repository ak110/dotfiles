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
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot
    from agent_toolkit._hooks import progress_evidence

SELF_CHECK_INTERVAL_SECONDS = 30 * 60
STATE_KEY = "progress_self_check"
SOURCE = "progress-self-check"
_ORPHAN_KEEP_NOTICE_SECONDS = 24 * 60 * 60

_llm_notice = _notice_formatter(SOURCE)

_SELF_CHECK_NOTICE_BODY = (
    "通知時刻は点検結果ではない。`main-reporting.md`「進捗点検」で完成条件の根拠と残工程を照合し、"
    "差があれば記録を更新して未達と処置を報告してください。"
)
_DELEGATED_NOTICE_BODY = "取得済みの完成条件の根拠と残工程を照合してください。委譲元の判断が必要な差は直上へ通知してください。"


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


def current_restart(notes: pathlib.Path, path: pathlib.Path, body: str, at: float) -> bool:
    from agent_toolkit._atk.wi.constants import OBSERVATION_RESUME_HEADING  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import markdown_headings  # pylint: disable=import-outside-toplevel
    from agent_toolkit._git import command as git  # pylint: disable=import-outside-toplevel

    markers = [
        token.map[1]
        for token, name in markdown_headings.top_level_atx_headings(body, 2)
        if name.strip() == OBSERVATION_RESUME_HEADING and token.map is not None
    ]
    if not markers or not path.is_relative_to(notes):
        return False
    lines = body.splitlines()
    row = next((i for i in range(markers[-1], len(lines)) if lines[i].strip()), None)
    if row is None or lines[row].strip() != "- 再開区分: 再実装へ戻す":
        return False
    result = git.run(
        ["blame", "--line-porcelain", "-L", f"{row + 1},{row + 1}", "--", str(path.relative_to(notes))],
        cwd=notes,
        capture_output=True,
        text=True,
        timeout=2.0,
        recover_stale_lock=False,
    )
    if result.returncode:
        return False
    fields = result.stdout.splitlines()
    if not fields or not fields[0].split() or not fields[0].split()[0].strip("0"):
        return False
    boundary = next((line.removeprefix("committer-time ") for line in fields if line.startswith("committer-time ")), "")
    return boundary.isascii() and boundary.isdigit() and len(boundary) < 12 and at >= int(boundary)


def _repository_transfer_issue(
    assigned: progress_evidence.Assignments,
    label: str,
    processable: frozenset[tuple[str, str]] | None,
    waiting: dict[tuple[str, str, str], str],
) -> str | None:
    sessions = assigned.repository_sessions.get(label, set())
    if len(sessions) != 1:
        return f"{label}: 移管元の担当未確認"
    session = next(iter(sessions))
    running = session in (assigned.live_sessions or ())
    if not (running or session in assigned.terminal_sessions) or processable is None or not assigned.complete:
        return f"{label}: 移管の終了・実受領の根拠未確認"
    pending = assigned.pending_by_parent.get(session)
    if pending is None:
        return f"{label}: 移管元のレーンの割当を未確認"
    expected = pending & processable - assigned.integrations.keys()
    received = expected & assigned.direct_receipts
    accepted = (expected & assigned.direct_selection) - received
    missing = expected - received
    delayed = {waiting[(session, *item)] for item in missing if (session, *item) in waiting}
    if not running and not missing:
        return None
    if not received and not accepted and not delayed:
        status = "旧担当が稼働中・移管未実行" if running else "旧担当は終了・直営への移管未実行"
    else:
        status = "旧担当の終了待ち" if running else "旧担当は終了"
        status += f"、実受領{len(received)}件、起動受付後の受領待ち{len(accepted)}件"
    if delayed:
        status += f"。根拠付き待機（{min(delayed)}）"
    if missing:
        status += f"。直営レーンの実受領を未確認{len(missing)}件（例 {min(missing)[1]}）"
    return f"{label}: 統括が決めた移管。{status}"


def transfer_status(
    assigned: progress_evidence.Assignments, *, target: str, wi: str, previous: str, successor: str | None, waiting: bool
) -> str:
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
    processable: frozenset[tuple[str, str]] | None = None,
) -> tuple[str, ...]:
    import json  # pylint: disable=import-outside-toplevel
    import re  # pylint: disable=import-outside-toplevel
    from functools import partial  # pylint: disable=import-outside-toplevel

    from agent_toolkit._agents_server.shared_layout import valid_session_id  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import headings  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common.wi_layout import DATED_NAME  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks import progress_evidence  # pylint: disable=import-outside-toplevel

    contract = root / "work-contract.md"
    if not contract.is_file():
        return ()
    body = progress_evidence.checked(partial(progress_evidence.read_evidence, contract), None)
    if body is None:
        return ("統括が決めた移管の根拠未確認（作業契約を読めない）",)
    prefix = "- 移管: "
    details: list[str] = []
    scheduled: dict[tuple[str, str, str], str] = {}
    for line in headings.last_h2_section_lines(body, "完遂事項") or ():
        if not line.startswith(prefix):
            continue
        row = progress_evidence.checked(partial(json.loads, line.removeprefix(prefix)), None)
        if not isinstance(row, dict):
            details.append("統括が決めた移管の根拠未確認（作業契約の移管行が不正）")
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
            details.append("統括が決めた移管の根拠未確認（対象・担当の対応を確かめる）")
            continue
        deadline = progress_evidence.checked(
            partial(progress_evidence.read_timestamp, row.get("再確認時刻"), now, future=True), None
        )
        reason = row.get("待機理由")
        waiting = deadline is not None and deadline > now and isinstance(reason, str) and bool(reason.strip())
        status = transfer_status(assigned, target=target, wi=wi, previous=previous, successor=successor, waiting=waiting)
        if status == "待機中" and deadline is not None:
            scheduled[(previous, target, wi)] = f"{row['再確認時刻']}、{reason}"
        if status != "完了":
            suffix = f"（{scheduled[(previous, target, wi)]}）" if (previous, target, wi) in scheduled else ""
            details.append(f"{target} {wi}: 統括が決めた移管（{status}）{suffix}。作業契約と担当の操作・受領を照合する")
    seen: set[str] = set()
    for paragraph in headings.last_h2_section_items(body, "完遂事項"):
        if "終了" not in paragraph or "引き継" not in paragraph or not ("直営" in paragraph or "レーン起動" in paragraph):
            continue
        matches = re.findall(r"(?<![A-Za-z0-9_-])repo-[A-Za-z0-9_-]+", paragraph)
        for label in matches:
            if label not in seen:
                seen.add(label)
                if issue := _repository_transfer_issue(assigned, label, processable, scheduled):
                    details.append(issue)
    return tuple(details)


def time_overruns(
    scope: RepositorySnapshot,
    processing: dict[str, float] | None,
    selected: dict[tuple[str, str], float],
    now: float,
    *,
    selection: frozenset[tuple[str, str]] = frozenset(),
    writes: dict[tuple[str, str], frozenset[str]] | None = None,
    waiting: frozenset[str] = frozenset(),
    completed: frozenset[str] = frozenset(),
) -> tuple[tuple[tuple[str, float, float, int, bool], ...], tuple[str, ...]] | None:
    from functools import partial  # pylint: disable=import-outside-toplevel
    from statistics import median  # pylint: disable=import-outside-toplevel

    from agent_toolkit._atk.wi import constants, headings  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks.progress_evidence import checked, evidence_field, read_timestamp  # pylint: disable=import-outside-toplevel

    if processing is None:
        return None
    write_sets = writes or {}
    key = scope.repository.key

    def size(name: str) -> int | None:
        files = write_sets.get((key, name))
        return len(files) if files is not None else None

    history: dict[int | None, list[float]] = {}
    for path, _, body, state, kind in scope.entries:
        if state == constants.WI_STATE_ADOPTED and kind == constants.WI_TYPE_AWI and path.name in processing:
            lines = headings.last_h2_section_lines(body, "処理結果") or ()
            ended = checked(partial(read_timestamp, evidence_field(lines, "処理日時"), now), None)
            if ended is not None and ended > processing[path.name]:
                history.setdefault(size(path.name), []).append(ended - processing[path.name])
    estimates = {count: (median(elapsed), len(elapsed)) for count, elapsed in history.items() if len(elapsed) >= 3}
    if not estimates:
        return None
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
        if stamp is None or (estimate := estimates.get(size(name))) is None:
            missing.append(name)
        elif now - stamp > estimate[0]:
            overdue.append((name, now - stamp, *estimate, from_selection))
    return tuple(sorted(overdue)), tuple(sorted(missing))


_THROUGHPUT_WINDOW = 3 * 60 * 60
_TARGET_CHECK_INTERVAL = 60 * 60
_INITIAL_TARGET = 30
_TARGET_INCREASE = 1.2
_TARGET_STREAK = 2
_QUEUE_MULTIPLIER = 3
_WAIT_SECONDS = 15 * 60
_CPU_MULTIPLIER = 2
_OVERRUN_MULTIPLIER = 2
_OVERRUN_LISTED = 3


def _throughput_history(notes: pathlib.Path, now: float) -> tuple[dict[str, int], dict[str, int]] | None:
    from functools import partial  # pylint: disable=import-outside-toplevel

    from agent_toolkit._common.wi_layout import DATED_NAME  # pylint: disable=import-outside-toplevel
    from agent_toolkit._git import command as git  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks.progress_evidence import checked  # pylint: disable=import-outside-toplevel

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
                "HEAD",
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


def _queue_pressure(now: float) -> tuple[int, int, float] | None:
    from itertools import islice  # pylint: disable=import-outside-toplevel

    from pyfltr import file_lock  # pylint: disable=import-outside-toplevel
    from pyfltr.command import execution_slot  # pylint: disable=import-outside-toplevel

    try:
        root = execution_slot.default_lock_dir()
        pending = list(islice(root.glob("execution.wait-*"), 257))
        if len(pending) > 256:
            return None
        ages = []
        for path in pending:
            if path.is_symlink() or (held := file_lock.probe_lock(path)) is None:
                return None
            if held:
                try:
                    ages.append(max(0.0, now - path.stat().st_mtime))
                except FileNotFoundError:
                    continue
        return execution_slot.slot_count(), len(ages), max(ages, default=0.0)
    except AttributeError, OSError, ValueError:
        return None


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

    from agent_toolkit._hooks.progress_evidence import checked, read_timestamp  # pylint: disable=import-outside-toplevel

    cutoff = previous if previous is not None and 0 <= previous < now else now - SELF_CHECK_INTERVAL_SECONDS
    scopes: dict[pathlib.Path, set[str]] = defaultdict(set)
    good = [scope for scope in progress.repositories if scope.problem is None]
    for scope in good:
        scopes[scope.private_notes].update(path.name for path, *_ in scope.entries)
    ready = {path.name for scope in good for path, *_ in scope.candidates}
    active = {session for _, session in assigned.lane_worktrees}
    additions: dict[str, int] = {}
    adopted: dict[str, int] = {}
    complete = len(good) == len(progress.registered)
    for notes, names in scopes.items():
        history = _throughput_history(notes, now)
        if history is None:
            complete = False
            continue
        for observed, collected in zip(history, (additions, adopted), strict=True):
            collected.update({name: stamp for name, stamp in observed.items() if name in names})
    integrated = {name: time for (_, name), time in assigned.integration_times.items() if name in observation_wait}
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
        f"adopted {suffix(count(adopted), complete)}、統合済み（観測待ち）{suffix(count(integrated), assigned.complete)}、"
        f"新規{suffix(count(additions), complete)}、処理可能の残り{suffix(len(ready), len(good) == len(progress.registered))}"
    )
    if (queue := _queue_pressure(now)) is not None:
        slots, waiting, longest = queue
        queue_text = f"検証枠の待ち{waiting}件（{slots}枠、最大{_format_elapsed(longest)}）"
        if waiting >= slots * _QUEUE_MULTIPLIER or longest >= _WAIT_SECONDS:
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
        "\n点検の契約は`progress-evidence.md`「処理量と打ち手」。最初の報告に4件数と律速の値を入れ、該当時は打ち手を記す。"
    )
    triggers = f"\n要打ち手: {'、'.join(sorted(remarks))}。" if remarks else ""
    return (
        f"\nWI処理量: {figures}。区間{_format_elapsed(now - cutoff)}。"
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
    from datetime import datetime  # pylint: disable=import-outside-toplevel
    from functools import cache, partial  # pylint: disable=import-outside-toplevel

    from agent_toolkit._atk.managed_temp import find_session_temp  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import constants, headings  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.listing import recorded_observation_wis  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks import progress_evidence  # pylint: disable=import-outside-toplevel

    assigned = progress_evidence.assignments(session_id, progress, state, now)
    from agent_toolkit._hooks.progress_history import processing_times  # pylint: disable=import-outside-toplevel

    processing_times_at = cache(processing_times)
    complete = assigned.complete
    details: list[str] = []
    if assigned.plan_missing:
        details.append("稼働レーンの計画を取得できない。選定と作業用の計画を照合する")
    ready_by_target: dict[str, set[str]] = {}
    external_waits: dict[str, set[str]] = {}
    observation_wait: set[str] = set()
    remarks: set[str] = set()
    verify_capacity = False
    for scope in progress.repositories:
        key = scope.repository.key
        if scope.problem:
            details.append(f"{key}: 現在の候補を取得できない（{scope.problem}）。共通の候補取得を確認する")
            continue
        selected_observations = frozenset(name for target, name in assigned.observation_only if target == key)
        observations = frozenset(recorded_observation_wis(scope, selected=selected_observations))
        records = progress_evidence.read_reflections(scope, observations, now)
        observation_wait.update(observations)
        external_waits[key] = {
            name
            for name, reason in scope.readiness.blocked_reasons.items()
            if reason in {"dependency-unmet-external", "cooldown-until"}
        } | {name for name, (_, waiting, _) in records.items() if waiting is True}
        unknown_observation = []
        missing: set[str] = set()
        late_start = []
        unknown_start = []
        candidates = {entry[0].name: entry for entry in scope.candidates}
        ready = set(scope.readiness.ready).intersection(candidates)
        ready_by_target[key] = ready
        if any(
            state == constants.WI_STATE_PROCESSING
            or (state == constants.WI_STATE_INBOX and (key, path.name) in assigned.selection)
            for path, _, _, state, kind in scope.entries
            if kind == constants.WI_TYPE_AWI
        ):
            overruns = time_overruns(
                scope,
                processing_times_at(scope.private_notes, now),
                assigned.selected_by,
                now,
                selection=frozenset(assigned.selection),
                writes=assigned.writes,
                completed=frozenset(wi for wi, (reflected, _, _) in records.items() if reflected is True),
                waiting=frozenset(
                    wi
                    for wi, (_, waiting, available) in records.items()
                    if waiting is True or (available is not None and available > now)
                ),
            )
            if overruns is None:
                details.append(f"{key}: 採用までの実測を未確認（経過の超過は判定できない）")
            else:
                overdue, unknown = overruns
                if unknown:
                    details.append(f"{key}: 経過の起点または見込み未確認{len(unknown)}件（例 {unknown[0]}）")
                if any(elapsed > expected * _OVERRUN_MULTIPLIER for _, elapsed, expected, _, _ in overdue):
                    remarks.add("見込み超過")
                for wi, elapsed, expected, samples, fallback in sorted(overdue, key=lambda item: -item[1])[:_OVERRUN_LISTED]:
                    since = "確認できた選定時点から少なくとも" if fallback else "processingから"
                    text = f"採用{samples}件の中央値{_format_elapsed(expected)}"
                    details.append(
                        f"{key} {wi}: 見込み超過（{since}{_format_elapsed(elapsed)}、{text}）。レーンの現物を確認する"
                    )
                if len(overdue) > _OVERRUN_LISTED:
                    details.append(f"{key}: 見込み超過は計{len(overdue)}件（上位{_OVERRUN_LISTED}件のみ表示）")
        old_marks = {wi for target, wi in assigned.integrated_marks if target == key}
        current = {
            entry[0].name: (entry[0], entry[2])
            for entry in scope.entries
            if entry[0].name in old_marks and entry[3] in constants.WI_PROCESSABLE_STATES and entry[4] == constants.WI_TYPE_AWI
        }
        for wi in progress_evidence.awaiting_push(scope, assigned, frozenset(entry[0].name for entry in scope.entries)):
            details.append(f"{key} {wi}: 統合済み・ローカルの追跡先に未反映。公開担当の結果を確認する")
        for wi, (path, body) in sorted(current.items()):
            identity = (key, wi)
            owner = assigned.for_wi(key, wi)
            event = assigned.started.get(identity)
            reflected, waiting, _ = records.get(wi, (None, None, None))
            resume = headings.last_h2_section_lines(body, constants.OBSERVATION_RESUME_HEADING) or ()
            mode = next((line.rstrip() for line in resume if line.strip()), "")
            if waiting is True or scope.readiness.blocked_reasons.get(wi):
                status = "待機中"
            elif owner is True and event and event[1] and current_restart(scope.private_notes, path, body, event[0]):
                status = "実再開を確認"
            elif wi in observations and reflected is True:
                status = "反映後の観測・採否が残る"
            elif wi in ready and mode == "- 再開区分: 再実装へ戻す":
                status = "再実装が残る。現在の割当と実再開を照合する"
            elif wi in ready and owner is False:
                status = "処理可能・担当なし。現行の成果と再開条件を照合する"
            else:
                status = "現在の担当・成果を未確認"
            details.append(f"{key} {wi}: 旧統合済み表示と現状を照合（{status}）")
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
            if assigned.for_wi(key, wi) is False:
                if (handoff := assigned.pending_handoffs.get(identity)) is not None:
                    details.append(f"{key} {wi}: {handoff}。完了返却と次の担当を確認する")
                elif identity in assigned.failed_wis:
                    details.append(f"{key} {wi}: 担当が途中で終了。検証・引き継ぎの結果を確認する")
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
        live_lanes = {session for target, session in assigned.lane_worktrees if target == key}
        unassigned = {
            wi for wi in ready - observations if (key, wi) not in assigned.selection and assigned.for_wi(key, wi) is False
        }
        if unassigned:
            remarks.add("担当のいないWI")
        if live_lanes and unassigned:
            available = len(live_lanes) < scope.lane_limit
            detail = "空きあり" if available else "上限を使用中"
            details.append(
                f"{key}: 稼働{len(live_lanes)}/{scope.lane_limit}レーン、処理可能な担当なし{len(unassigned)}件"
                f"（{detail}。例 {min(unassigned)}）。選定と計画の割当を確認する"
            )
            if available:
                verify_capacity = True
                details.extend(_write_capacity(key, unassigned, assigned))
        assignment = assignment_status(
            processable_count=len(ready),
            assigned=True if key in assigned.targets else False if complete and key not in assigned.uncertain else None,
        )
        if assignment == "action":
            details.append(f"{key}: 対象担当なし（処理可能{len(ready)}件、例 {min(ready)}）")
        elif assignment == "unknown":
            details.append(f"{key}: 対象の稼働担当未確認（処理可能{len(ready)}件）")
    if verify_capacity:
        details.append(_verification_capacity())
    for key, issue in progress_evidence.publication_problems(progress, assigned):
        details.append(f"{key}: {issue}")
    for key, session, issue in progress_evidence.verification_problems(assigned):
        details.append(f"{key}: {issue}（{session}）。通常の統合検証の記録と再開位置を確認する")
    for key, session, issue in progress_evidence.review_problems(assigned):
        details.append(f"{key}: {issue}（{session}）。指摘と現在の修正・検証結果を照合する")
    for (key, session), remaining in assigned.lane_pending.items():
        raw_activity = assigned.last_activity.get(session)
        activity = progress_evidence.checked(partial(progress_evidence.read_timestamp, raw_activity, now), None)
        if activity is not None and now - activity >= _WAIT_SECONDS and remaining <= external_waits.get(key, set()):
            remarks.add("遊休")
    stalled = progress_evidence.stalled_lanes(assigned, now, SELF_CHECK_INTERVAL_SECONDS)
    for key, session, activity, latest in stalled:
        received = {wi for owner, target, wi in assigned.receipts if owner == session and target == key}
        if received and not received.intersection(ready_by_target.get(key, ())):
            continue
        label = "停滞" if received else "遊休"
        details.append(
            f"{key}: レーンの{label}候補（{session}、最終活動から{_format_elapsed(now - activity)}、"
            f"最新commitから{_format_elapsed(now - latest)}）。差分・検証・レビューの現物を確認する"
        )
    if (root := find_session_temp(session_id)) is not None:
        processable = frozenset(
            (scope.repository.key, path.name)
            for scope in progress.repositories
            for path, _, _, status, kind in scope.entries
            if kind == constants.WI_TYPE_AWI and status in constants.WI_PROCESSABLE_STATES
        )
        details.extend(transfers(root, assigned, frozenset(row.key for row in progress.registered), now, processable))
    throughput = _throughput_text(progress, assigned, observation_wait, now, previous, remarks, transcript_records or [])
    if not details:
        return throughput
    checked = datetime.fromtimestamp(now).strftime("%m-%d %H:%M")
    return (
        throughput
        + f"\n対象別の進行点検（{checked}、{len(progress.repositories)}対象）: "
        + "。\n".join(details)
        + "。 観測は`process-wi-observation.md`へ、担当・着手は選定と実受領の照合へ戻る。"
    )


def _write_capacity(key: str, names: set[str], assigned: progress_evidence.Assignments) -> tuple[str, ...]:
    active = {identity for identity in assigned.wis if identity[0] == key}
    writes = {path for identity in active for path in assigned.writes.get(identity, ())}
    overlaps = {wi for wi in names if writes.intersection(assigned.writes.get((key, wi), ()))}
    rest = names - overlaps
    unknown = rest if active - assigned.writes.keys() else {wi for wi in rest if (key, wi) not in assigned.writes}
    return tuple(
        f"{key}: {label}{len(matches)}件（例 {min(matches)}）"
        for label, matches in (
            ("稼働中の担当と書込対象が重なるため待機", overlaps),
            ("配分候補の書込対象未確認", unknown),
            ("書込対象が重ならない配分候補", rest - unknown),
        )
        if matches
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


def _new_wi_text(
    session_id: str,
    recipient: str,
    now: float | None = None,
    state: dict | None = None,
    *,
    include_current: bool = True,
    transcript_path: object = None,
) -> tuple[str, str | None]:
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
        return f"新着WIは未確認。対象別の進行も未確認。{error.message}" + unavailable, None
    except (Exception, SystemExit) as error:  # pylint: disable=broad-exception-caught
        return (
            f"新着WIは未確認（{type(error).__name__}）。対象別の進行も未確認。`atk wi list`で確かめてください。" + unavailable,
            None,
        )
    if progress is None:
        return "新着WIは未確認（候補取得なし）。対象別の進行も未確認。" + unavailable, None
    try:
        point_text = (
            _point_text(session_id, progress, now, context, previous=previous, transcript_records=records)
            if include_current
            else ""
        )
    except (Exception, SystemExit) as error:  # pylint: disable=broad-exception-caught
        point_text = f"対象別の進行は未確認（{type(error).__name__}）。" + unavailable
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
        context = state.copy()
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
        _new_wi_text(
            session_id,
            agent_id,
            current_time,
            context,
            include_current=parent_notice,
            transcript_path=payload.get("transcript_path"),
        )
        if is_process_loop
        else ("", None)
    )
    orphans = _orphan_worktree_notice(payload.get("cwd"), current_time) if parent_notice else ""
    phase_instruction = "\n工程の所要と手続きの反復はprocess-loop.mdの30分点検で確かめてください。" if is_process_loop else ""
    substance = new_wis + instruction + phase_instruction + orphans
    with _notice.notice_cycle(session_id, "progress_self_check", agent_id):
        text = _llm_notice(elapsed_text + previous_text + substance, tag="notice", repeat_identity=substance)
    if text and wi_snapshot is not None:
        _notice.stage_new_wi_preview(text, session_id, agent_id, wi_snapshot)
    return text or None
