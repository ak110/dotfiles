"""process-loop画面の最新の機械集計。会話の起動・配送は行わない。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import datetime
import io
import logging
import os
import pathlib
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import Any

# SSH先のヘルパーは集計だけを使い、quartを持たない。  pyfltr: allow-comment
lazy import quart

from agent_toolkit._atk import candidate_exclusions, claude_connection, codex_connection, config, status_resources
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.loop import orchestrator_status, runner, state_file, supervisor, supervisor_streaks
from agent_toolkit._atk.serve import process_loop_remote, wi_operations
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import observation_record
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi.constants import OBSERVATION_ONLY_RESUME_LINE
from agent_toolkit._common import claude_quota_guard, codex_reserve, display_time, status_reader, unavailable_candidates
from agent_toolkit._common.wi_layout import DATED_NAME, entry_path
from agent_toolkit._git import command as git
lazy from agent_toolkit._atk.serve import loop_observations
lazy from agent_toolkit._atk.serve.sessions_models import SessionsContext
lazy from agent_toolkit._atk.serve.shell_routes import json_no_store

logger = logging.getLogger(__name__)

INTERVAL = 1800
WINDOW = 10800
# 処理量の目標（マージ用AWIを除いた直近3時間の採用件数）。`status`と`snapshot`が同じ値を示す。 pyfltr: allow-comment
TARGET_REGULAR_3H = 60
clock = time.time


def _git_read(notes: pathlib.Path, args: list[str], *, request: bytes | None = None) -> bytes | None:
    try:
        result = git.run(
            args,
            cwd=notes,
            capture_output=True,
            input=request,
            timeout=5,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            recover_stale_lock=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return result.stdout if not result.returncode else None


def _observation_blobs(notes: pathlib.Path, oids: set[bytes]) -> dict[bytes, bool] | None:
    if not oids:
        return {}
    raw = _git_read(notes, ["cat-file", "--batch"], request=b"\n".join(sorted(oids)) + b"\n")
    if raw is None or len(raw) > 4 * 1024 * 1024:
        return None
    stream = io.BytesIO(raw)
    observed = {}
    for _ in oids:
        header = stream.readline().split()
        if len(header) != 3 or header[0] not in oids or header[1] != b"blob" or not header[2].isdigit():
            return None
        blob = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            return None
        try:
            lines = observation_record.latest_lines(blob.decode("utf-8")) or ()
        except UnicodeError:
            return None
        observed[header[0]] = next((line.rstrip() for line in lines if line.strip()), "") == OBSERVATION_ONLY_RESUME_LINE
    return observed if observed.keys() == oids else None


def _observation_transitions(notes: pathlib.Path, raw: bytes, now: float) -> dict[str, int] | None:
    events: list[tuple[str, int, bytes | None, bytes]] = []
    for block in raw.split(b"\x1e")[1:]:
        stamp, _, changes = block.partition(b"\0")
        fields = changes.strip(b"\n\0").split(b"\0") if changes.strip(b"\n\0") else []
        if not stamp.isdigit() or len(fields) % 2:
            return None
        if int(stamp) > now:
            continue
        for metadata, path in zip(fields[::2], fields[1::2], strict=True):
            name = pathlib.PurePosixPath(os.fsdecode(path)).name
            if not DATED_NAME.fullmatch(name):
                continue
            parts = metadata.split()
            if len(parts) != 5 or parts[4] not in {b"A", b"M"}:
                return None
            events.append((name, int(stamp), parts[2] if parts[4] == b"M" else None, parts[3]))

    blobs = _observation_blobs(notes, {oid for _, _, before, after in events for oid in (before, after) if oid is not None})
    if blobs is None:
        return None
    result: dict[str, int] = {}
    for name, stamp, before, after in events:
        if blobs[after] and (before is None or not blobs[before]):
            result[name] = max(stamp, result.get(name, 0))
    return result


def _history(
    notes: pathlib.Path, now: float, *, observations: bool = False, touched: bool = False
) -> tuple[dict[str, int], dict[str, int]] | None:
    """直近3時間のWIの新規と採用の時刻を返す。

    `observations`は観測待ちへ移った時刻、`touched`は採用に限らず変更された最後の時刻を2つ目に返す。  pyfltr: allow-comment
    """
    args = ["log", f"--since=@{int(now - WINDOW)}", "--max-count=257", "--no-renames", "--diff-filter=AM"]
    if observations:
        args += ["-G", OBSERVATION_ONLY_RESUME_LINE, "--format=%x1e%ct", "--raw", "--no-abbrev", "-z"]
    else:
        args += ["--format=%x1e%ct%x00%s", "--name-status", "-z"]
    raw = _git_read(notes, [*args, "HEAD", "--"])
    if raw is None or len(raw) > 512 * 1024 or raw.count(b"\x1e") > 256:
        return None
    if observations:
        waiting = _observation_transitions(notes, raw, now)
        return None if waiting is None else ({}, waiting)
    added: dict[str, int] = {}
    changed: dict[str, int] = {}
    for block in raw.split(b"\x1e")[1:]:
        raw_stamp, _, rest = block.partition(b"\0")
        title, _, paths = rest.partition(b"\0")
        fields = paths.strip(b"\n\0").split(b"\0") if paths.strip(b"\n\0") else []
        if not raw_stamp.isdigit() or len(fields) % 2:
            return None
        stamp = int(raw_stamp)
        if stamp > now:
            continue
        for change, raw in zip(fields[::2], fields[1::2], strict=True):
            path = pathlib.PurePosixPath(raw.decode("utf-8", errors="surrogateescape"))
            if not DATED_NAME.fullmatch(path.name):
                continue
            if change == b"A":
                added[path.name] = min(stamp, added.get(path.name, stamp))
            if touched or (title.startswith(b"chore: process ") and title.endswith(b" (adopted)")):
                changed[path.name] = max(stamp, changed.get(path.name, stamp))
    return added, changed


def _rotation_times(state: dict[str, Any]) -> list[float] | None:
    rows = state.get("orchestrators")
    if not isinstance(rows, list):
        return None
    result = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        if row.get("predecessor"):
            stamp = row.get("started_at")
            if not isinstance(stamp, int | float) or isinstance(stamp, bool):
                return None
            result.append(stamp)
    return result


def claude_guard_state(now: float, *, explain_release: bool = False) -> str | bool | None:
    """Claudeの週次のペース保護が止めていれば理由と解除見込みの文、いなければ偽、観測が古ければNone。  pyfltr: allow-comment"""
    threshold = config.claude_reserve_threshold()
    if threshold is None:
        return False
    window, prediction = claude_quota_guard.observed(now=now)
    if window is None or claude_quota_guard.stale(window, now=now):
        return None
    configured = threshold
    threshold = claude_quota_guard.effective_threshold(configured, window, now=now)
    decision = claude_quota_guard.evaluate(prediction, threshold=threshold, window=window, now=now)
    if decision.blocked:
        reason = {"reached": "上限到達", "threshold": "閾値", "pace": "ペース"}.get(decision.reason or "", "不明")
        released = claude_quota_guard.released_at(window, threshold=configured, now=now)
        estimate = claude_quota_guard.format_release_estimate(released, explain=explain_release)
        until = f"、{estimate}" if estimate else ""
        return f"週次枠の保護（理由 {reason}、閾値 {threshold:g}%{until}）"
    return None if prediction.kind in {"missing", "expired"} else False


def claude_quota_pressed(now: float) -> bool:
    """Claudeの週次枠が、新規の起動を止めているか、リセット前に尽きる見込みか。  pyfltr: allow-comment

    見込みは、保護の設定を外している間と、保護が働かない週の終わりにも見る。
    観測が古い時と読めない時は偽とする。
    """
    try:
        if isinstance(claude_guard_state(now), str):
            return True
        window, prediction = claude_quota_guard.observed(now=now)
        if window is None or claude_quota_guard.stale(window, now=now):
            return False
        return prediction.kind in {"reached", "exhausted"}
    except OSError, ValueError:
        return False


def _usage(now: float) -> dict[str, str | bool | None]:
    def codex_reserve_state() -> str | bool | None:
        margin = config.codex_reserve_margin()
        if margin is None:
            return False
        reserve = codex_reserve.observed(now=now, margin_percent=margin)
        if reserve is None or codex_reserve.stale(reserve, now=now):
            return None
        return reserve.describe() if reserve.reached else False

    codex = codex_reserve_state()
    return {"Claude": claude_guard_state(now), "Codex": codex}


def _alternatives(usage: dict[str, str | bool | None], now: float) -> dict[str, list[str] | None]:
    try:
        claude = claude_connection.candidates("delegate").connections
        codex = codex_connection.provider_entries("delegate")
        connections = {
            "claude": {item.kind for item in claude},
            "codex": {kind for kind, _ in codex} if codex_connection.managed() else {"inherit"},
        }
        labels = {
            "inherit": "既定の接続",
            "subscription": "サブスクリプション",
            "credits": "クレジット",
            "payg": "予算内の従量課金",
        }
        result: dict[str, list[str] | None] = {}
        for stage in ("execute", "review", "review_fast", "chores", "chores_fast", "write"):
            found = set()
            unknown = False
            recorded = unavailable_candidates.load_unavailable_candidates(
                stage, "delegate", now=datetime.datetime.fromtimestamp(now, datetime.UTC)
            )
            for candidate in config.parse_unresolved_model_candidates(stage):
                engine = candidate[0]
                rejection = recorded.get(candidate)
                if rejection and candidate_exclusions.excludes_recorded(engine, rejection):
                    continue
                if engine not in connections:
                    found.add(engine)
                    continue
                for kind in connections[engine]:
                    guard = usage[engine.capitalize()]
                    if kind not in {"inherit", "subscription"} or guard is False:
                        found.add(f"{engine.capitalize()}・{labels[kind]}")
                    elif guard is None:
                        unknown = True
            if unknown and found:
                found.add("一部の接続は未確認")
            result[stage] = sorted(found) if found or not unknown else None
        return result
    except OSError, ValueError:
        return {"工程別": None}


# pyfltr: allow-comment オーケストレーターが動いていないことを示す失敗の記録。画面は同じ状態の「停止」を重ねて出さない。
ORCHESTRATOR_STREAKS = frozenset({supervisor.LAUNCH, supervisor.STOPS})
AUTOMATIC_CHECK_STREAKS = frozenset({supervisor.WAKE_RECEIPT, supervisor.WAKE_RELEASE})


def _failures(state: dict[str, Any] | None, now: float) -> list[dict[str, Any]]:
    """長引く失敗の理由と次の操作。自動で再確認する2種類は打てる手と区別する。  pyfltr: allow-comment

    上限より前の失敗は自動の試し直しで解けることが多く、ユーザーの打てる手がないため出さない。
    止んだ失敗（`supervisor_streaks.alive`が偽）と、操作名を持たない旧版の記録も出さない。
    """
    streaks = (state or {}).get("failure_streaks")
    if not isinstance(streaks, dict):
        return []
    failures = []
    for key, streak in streaks.items():
        if (
            not isinstance(streak, dict)
            or not isinstance(streak.get("label"), str)
            or not (streak.get("logged") or streak.get("notified"))
            or not supervisor_streaks.alive(streak, now)
        ):
            continue
        failures.append(
            {
                "label": streak["label"],
                "since": streak.get("since"),
                "shown": str(streak.get("reason") or "") if streak.get("show_reason", True) else "",
                "hint": str(streak.get("hint") or ""),
                "orchestrator": key in ORCHESTRATOR_STREAKS,
                **({"automatic_check": True} if key in AUTOMATIC_CHECK_STREAKS else {}),
            }
        )
    return sorted(failures, key=lambda failure: float(failure["since"] or 0))


def orchestrator_display(state: dict[str, Any] | None, running: bool | None) -> str | None:
    if state is None or running is None:
        return None
    if not running:
        return "停止"
    waits = orchestrator_status.launch_waits(state)
    owner, session = state.get("supervisor_id"), state.get("orchestrator")
    status = None
    if not waits and session is not None:
        if not isinstance(owner, str) or not isinstance(session, str):
            return None
        snapshot = status_reader.load_root(owner)
        if snapshot.failures:
            return None
        if session in snapshot.sessions:
            status = snapshot.sessions[session].get("status") or ""
    label = orchestrator_status.classify(waits, status)
    if waits:
        for key in ("failure_pause_until", "launch_wait_until", "usage_limit_until"):
            if isinstance(until := state.get(key), (int, float)):
                return f"{label} {display_time.format_display_time(until)}"
    return label


def _count(times: Sequence[float] | None, now: float, window: int) -> int | None:
    return None if times is None else sum(now - window < stamp <= now for stamp in times)


def _queue(operations: wi_operations.Operations) -> list[dict[str, object]] | None:
    try:
        rows, warnings = operations.process_loop_queue()
    except OSError, ValueError:
        return None
    return None if warnings or any(row["kind"] == "unknown" for row in rows) else rows


def _merge_names(operations: wi_operations.Operations) -> frozenset[str] | None:
    try:
        names, warnings = operations.merge_awi_names()
    except OSError, ValueError:
        return None
    return None if warnings else names


def _throughput(
    history: tuple[dict[str, int], dict[str, int]] | None,
    queue: list[dict[str, object]] | None,
    merges: frozenset[str] | None,
    now: float,
) -> dict[str, Any]:
    adopted = None if history is None else history[1]
    regular = None if adopted is None or merges is None else [t for name, t in adopted.items() if name not in merges]
    every = None if adopted is None else list(adopted.values())
    return {
        "windows": [
            {"adopted": _count(every, now, window), "adopted_regular": _count(regular, now, window)}
            for window in (INTERVAL, WINDOW)
        ],
        "ready_regular": None
        if queue is None
        else sum(
            row["ready"] is True and row["kind"] == "awi" and row["state"] == "inbox" and not row.get("merge_branch")
            for row in queue
        ),
        "ready_regular_with_processing": None
        if queue is None
        else sum(row["ready"] is True and row["kind"] == "awi" and not row.get("merge_branch") for row in queue),
    }


def _window_start_states(notes: pathlib.Path, now: float, names: Collection[str]) -> dict[str, str | None] | None:
    """直近3時間の窓の開始時点の各WIの状態を、その時点のcommitから読む。その時点に無かったWIはNoneにする。

    読めない時は全体をNoneにする。  pyfltr: allow-comment
    """
    if not names:
        return {}
    raw = _git_read(notes, ["rev-list", "-1", f"--before=@{int(now - WINDOW)}", "HEAD", "--"])
    if raw is None:
        return None
    commit = raw.strip().decode("ascii", errors="replace")
    if not commit:
        return dict.fromkeys(names)
    paths = {name: entry_path(notes, name).relative_to(notes).as_posix() for name in names}
    out = _git_read(notes, ["cat-file", "--batch"], request="".join(f"{commit}:{path}\n" for path in paths.values()).encode())
    if out is None or len(out) > 8 * 1024 * 1024:
        return None
    stream = io.BytesIO(out)
    states: dict[str, str | None] = {}
    for name in paths:
        header = stream.readline().split()
        if len(header) == 2 and header[1] == b"missing":
            states[name] = None
            continue
        if len(header) != 3 or header[1] != b"blob" or not header[2].isdigit():
            return None
        blob = stream.read(int(header[2]))
        stream.read(1)
        parsed = wi_frontmatter.parse_frontmatter(blob.decode("utf-8", errors="replace"))
        state = None if parsed is None else parsed[0].get("state")
        states[name] = state if isinstance(state, str) else None
    return states


def backlog(
    rows: Iterable[Mapping[str, object]] | None,
    lane_wis: Collection[str] | None,
    changes: tuple[dict[str, int], dict[str, int]] | None,
    start_states: Mapping[str, str | None] | None,
    now: float,
) -> int | None:
    """3時間より前から処理できる状態のまま採用されていない、マージ用でないAWIの件数（積み残し）を数える。

    数えるのは、今も選定候補（inboxで着手可能）で窓の開始時点もinboxだったものと、
    process-loopのレーンに割り当てて処理中で窓の開始時点にinboxか処理中だったものである。
    窓の開始時点の状態で、窓の中の保留の解除と押さえの解放を除き、本文への追記やコメントでは除かない。
    窓の中で投入されたもの、依存先が窓の中で変わったもの（回答・採用など）、冷却期限が窓の中で明けたものも除く。
    `changes`は`_history(touched=True)`、`start_states`は`_window_start_states`の結果を受け取る。
    読めない入力は0件と区別してNoneにする。  pyfltr: allow-comment
    """
    if rows is None or lane_wis is None or changes is None or start_states is None:
        return None
    added, touched = changes
    start = now - WINDOW
    count = 0
    for row in rows:
        name = str(row["filename"])
        if row["kind"] != "awi" or row.get("merge_branch") or name in added:
            continue
        initial = start_states.get(name)
        waiting = row["state"] == "inbox" and row["ready"] is True and initial == "inbox"
        in_lane = row["state"] == "processing" and name in lane_wis and initial in {"inbox", "processing"}
        if not (waiting or in_lane):
            continue
        dependencies = row.get("depends_on")
        if isinstance(dependencies, list) and any(str(dependency) in touched for dependency in dependencies):
            continue
        cooldown = wi_readiness.applicable_cooldown_until("awi", row.get("cooldown_until"))
        if cooldown is not None and cooldown.timestamp() > start:
            continue
        count += 1
    return count


def backlog_of(
    notes: pathlib.Path, rows: Iterable[Mapping[str, object]] | None, lane_wis: Collection[str] | None, now: float
) -> int | None:
    """private-notesの履歴を読んで積み残しを数える。`status`と`snapshot`が同じ読み方を使うため1か所に置く。

    private-notesがGitの作業ツリーでなければ、親のリポジトリを読まないよう未確認とする。  pyfltr: allow-comment
    """
    if rows is None or lane_wis is None or not (notes / ".git").exists():
        return None
    listed = list(rows)
    names = [str(row["filename"]) for row in listed if row["kind"] == "awi" and not row.get("merge_branch")]
    changes = _history(notes, now, touched=True)
    return backlog(listed, lane_wis, changes, _window_start_states(notes, now, names), now)


def verdict(adopted: int | None, waiting: int | None) -> str | None:
    """処理量の判定。採用が上限の`TARGET_REGULAR_3H`に届くか、積み残しが無ければ未達にしない。

    供給が少ない時は採用が上限に届かなくても、古い仕事を残していなければ、ループは投入された仕事を処理しきっている。
    判定できない時はNoneを返す。  pyfltr: allow-comment
    """
    if adopted is None:
        return None
    if adopted >= TARGET_REGULAR_3H:
        return "達成"
    if waiting is None:
        return None
    return "供給分を処理済み" if waiting == 0 else "未達"


def target_text(adopted: int | None, waiting: int | None) -> str:
    """`status`・`snapshot`・キューの再判定の伝言が同じ書き方で目標と判定を示すための文言。  pyfltr: allow-comment"""
    backlog_text = "未確認" if waiting is None else f"{waiting}件"
    return f"目標{TARGET_REGULAR_3H}件、積み残し{backlog_text}（{verdict(adopted, waiting) or '判定できない'}）"


def lane_wi_names() -> frozenset[str] | None:
    lanes = loop_judgment.lane_wis()
    return None if lanes is None else frozenset(name for names in lanes.values() for name in names)


def throughput(operations: wi_operations.Operations, now: float, *, judged: bool = False) -> dict[str, Any]:
    """直近30分と3時間の採用件数（全体とマージ用AWIを除く値）と、着手できる通常のAWIの件数（未着手の`ready_regular`と処理中を含む`ready_regular_with_processing`）を数える。

    process-loop画面と、オーケストレーター・監査役が読む`atk wi process-loop status`が同じ定義で数えるため1か所に置く。
    処理量の目標はマージ用AWIを除いた採用件数で比べる。`judged`では積み残しと判定（`verdict`）も返す。
    読めない値は0件と区別してNoneにする。  pyfltr: allow-comment
    """
    queue = _queue(operations)
    counts = _throughput(_history(operations.private_notes, now), queue, _merge_names(operations), now)
    if judged:
        waiting = backlog_of(operations.private_notes, queue, lane_wi_names(), now)
        counts["backlog_regular"] = waiting
        counts["verdict_regular"] = verdict(counts["windows"][1]["adopted_regular"], waiting)
    return counts


def collect(operations: wi_operations.Operations, directory: pathlib.Path, now: float, previous: int | None) -> dict[str, Any]:
    state = state_file.read(directory)
    lane_ids = loop_judgment.lanes()
    lane_wis = loop_judgment.lane_wis() if lane_ids else None
    judgment = loop_judgment.read_judgment(directory / "judgment.json")
    queue = _queue(operations)
    merges = _merge_names(operations)
    split = (
        None
        if lane_wis is None or merges is None
        else [(len(wis), wi_filters.is_integration_lane(wis, merges)) for wis in lane_wis.values()]
    )
    history = _history(operations.private_notes, now)
    observation_history = _history(operations.private_notes, now, observations=True)
    added = None if history is None else list(history[0].values())
    # readyは処理中の項目も数え、ready_inboxは新しいレーンへ割り当てられる未着手の項目だけを数える。  pyfltr: allow-comment
    ready = None if queue is None else sum(row["ready"] is True for row in queue)
    ready_inbox = None if queue is None else sum(row["ready"] is True and row["state"] == "inbox" for row in queue)
    unanswered = None if queue is None else sum(row["answered"] is False for row in queue)
    waiting = None if observation_history is None else list(observation_history[1].values())
    merge: Counter[str] = Counter()
    if queue is not None:
        for row in queue:
            if row["kind"] == "awi" and row.get("merge_branch"):
                if row["state"] == "inbox" and row["ready"] is True:
                    merge["ready"] += 1
                if row["state"] in {"hold", "processing"}:
                    merge[str(row["state"])] += 1

    counts = _throughput(history, queue, merges, now)
    rotations = _rotation_times(state) if state is not None else None
    try:
        usage = _usage(now)
    except OSError, ValueError:
        usage = {"Claude": None, "Codex": None}
    pressure = status_resources.queue_pressure(now)
    load = status_resources.load_pressure()
    heartbeat = directory / "runner.json"
    running = None if heartbeat.exists() and state_file.read_heartbeat(directory) is None else state_file.is_running(directory)
    new_hour = _count(added, now, 3600)
    rotation_count = _count(rotations, now, INTERVAL)
    backlog = None if ready is None or new_hour is None or previous is None else ready - new_hour >= previous
    display = orchestrator_display(state, running)
    reason = (judgment or {}).get("lane_reason")
    if isinstance(reason, dict):
        reason = {**reason, "current": None if lane_ids is None else sorted(lane_ids) == reason.get("lanes")}
    return {
        "at": now,
        "windows": [
            {
                **counted,
                "observation": _count(waiting, now, window),
                "added": _count(added, now, window),
                "rotations": _count(rotations, now, window),
            }
            for window, counted in zip((INTERVAL, WINDOW), counts["windows"], strict=True)
        ],
        "ready": ready,
        "ready_inbox": ready_inbox,
        "ready_regular": counts["ready_regular"],
        "ready_regular_with_processing": counts["ready_regular_with_processing"],
        "merge": None if queue is None else {key: merge[key] for key in ("ready", "hold", "processing")},
        "lanes": None if lane_ids is None else len(lane_ids),
        "lane_wis": None if split is None else sorted((size for size, integration in split if not integration), reverse=True),
        "integration_lanes": None if split is None else sum(integration for _, integration in split),
        "unanswered": unanswered,
        "usage": usage,
        "alternatives": _alternatives(usage, now),
        "pressure": pressure,
        "load": load,
        "judgment_known": judgment is not None,
        "reason": reason,
        "failures": _failures(state, now),
        "orchestrator_status": display,
        "actions": {
            **{
                f"{engine}のサブスクリプション委譲の停止": None if value is None else bool(value)
                for engine, value in usage.items()
            },
            "スーパーバイザーの停止": None if running is None else not running,
            "オーケストレーターの停止": None if display is None else display == "停止",
            "検証枠の飽和": None if pressure is None else pressure[1] >= 3 * pressure[0] or pressure[2] >= 900,
            "CPUの飽和": None if load is None else load[0] >= 2 * load[1],
            "交代の多発": None if rotation_count is None else rotation_count >= 2,
            "残りが減らない": False if ready == 0 else backlog,
        },
    }


class Samples:
    def __init__(self, sample: Callable[[float, int | None], dict[str, Any]]) -> None:
        self._sample = sample
        self._lock = threading.Lock()
        self._rows: dict[int, dict[str, Any]] = {}

    def get(self, now: float) -> dict[str, Any]:
        bucket = int(now) // INTERVAL
        with self._lock:
            if bucket not in self._rows:
                at_boundary = int(now) == bucket * INTERVAL
                previous = self._rows.get(bucket - 2, {}).get("boundary_ready") if at_boundary else None
                row = self._sample(bucket * INTERVAL, previous)
                self._rows[bucket] = {**row, "boundary_ready": row.get("ready") if at_boundary else None}
                self._rows = {key: value for key, value in self._rows.items() if bucket - 2 <= key <= bucket}
            return self._rows[bucket]


def register(app: quart.Quart, operations: wi_operations.Operations, context: SessionsContext) -> None:
    """スーパーバイザーが動くホストの集計を返す。

    serveのホストで動いていなければremote_hostsの動くホストで集計し、`host`にそのホストを添える。  pyfltr: allow-comment
    """
    store = loop_observations.register(app, context, runner.root)
    local = Samples(lambda now, _previous: throughput(operations, now))

    async def sample(_host: str) -> dict[str, Any]:
        host = loop_observations.active(store)
        now = clock()
        if host:
            at = int(now) // INTERVAL * INTERVAL
            remote = await process_loop_remote.read(context, host, process_loop_remote.STATUS, {"at": at, "previous": None})
            row = remote["status"]
            actions = row.get("actions", {})
            recent = row.get("windows", [{}])[0]
            return {
                "host": host,
                "at": row["at"],
                "lanes": row.get("lanes"),
                "windows": [{"adopted_regular": recent.get("adopted_regular")}],
                "orchestrator_status": row.get("orchestrator_status"),
                "actions": {"スーパーバイザーの停止": actions.get("スーパーバイザーの停止")},
            }
        counts = await asyncio.to_thread(local.get, now)
        state = await asyncio.to_thread(state_file.read, runner.root())
        running = await asyncio.to_thread(state_file.is_running, runner.root())
        lanes = await asyncio.to_thread(loop_judgment.lanes)
        return {
            "host": None,
            "at": int(now) // INTERVAL * INTERVAL,
            "lanes": len(lanes) if lanes is not None else None,
            "windows": [{"adopted_regular": counts["windows"][0]["adopted_regular"]}],
            "orchestrator_status": await asyncio.to_thread(orchestrator_display, state, running),
            "actions": {"スーパーバイザーの停止": not running},
        }

    store.register("loop-status", sample, 10)

    @app.get("/api/process-loop/status")
    async def process_loop_status() -> quart.Response:
        entry = store.get("loop-status")
        if entry.value is None:
            response = json_no_store({"error": "稼働状況を取得中です"})
            response.status_code = 503
            return response
        return json_no_store({**entry.value, "stale": entry.error is not None or store.get("loop-host").error is not None})
