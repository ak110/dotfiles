from __future__ import annotations

import datetime
import json
import pathlib
import re
from typing import Any, NotRequired, TypedDict

from agent_toolkit._atk import lane_records, lane_report
from agent_toolkit._atk.loop import lane_review_rounds
from agent_toolkit._common import session_launchers, task_documents

LANE_INPUT = "レーン識別子"
EXEC_ROLE = "exec.subagent.md"
_STEP_DIGEST = re.compile(r"-[0-9a-f]{8}$")
_PERMIT_LINE = re.compile(r"(?:^|: ?)統合許可(?:$|[。、\s])")


def stamp_of(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if float(value) > 0 else None
    if isinstance(value, str) and value:
        try:
            parsed = datetime.datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.UTC)
        return parsed.timestamp()
    return None


def report_entries(record_path: pathlib.Path, lane: str) -> list[tuple[float, str, pathlib.Path]]:
    directory = lane_report.reports_directory(record_path)
    if not directory.is_dir():
        return []
    entries = []
    for path in directory.glob(f"{lane}-*.json"):
        parsed = lane_report.parse_report_name(path)
        if parsed is not None and parsed[0] == lane:
            entries.append((parsed[1] / 1_000_000_000, parsed[2], path))
    return sorted(entries, key=lambda item: item[0])


def _reported_blocker_kind(path: pathlib.Path, record_path: pathlib.Path, lane: str) -> str | None:
    if not record_path.is_absolute() or path.parent != lane_report.reports_directory(record_path):
        return None
    try:
        report = lane_report.read_report(path)
    except OSError, UnicodeError, ValueError:
        return None
    if report.lane_id != lane or report.phase != "blocked" or report.blocker is None:
        return None
    kind = report.blocker.kind
    return kind if kind in ("context_handoff", "external_wait") else None


class VerificationRun(TypedDict):
    """統合時検証の1回の実行。`at`は終了時刻とし、記録に無い値はNoneとする。  pyfltr: allow-comment"""

    step: str
    argv_digest: str | None
    started_at: float | None
    elapsed: float | None
    at: float
    failed: bool
    reused: bool


class Stage(TypedDict):
    phase: str
    at: float | None
    blocker_kind: NotRequired[str]
    since_previous_seconds: NotRequired[int | None]


class Timeline(TypedDict):
    stages: list[Stage]
    integration_ready_count: int | None
    integrated_at: float | None
    ready_to_integrated_seconds: int | None
    ready_to_integrated_running: bool
    integration_permits: int | None
    verification_runs: int | None
    verification_failures: list[float] | None
    verification_steps: list[VerificationRun] | None
    review_count: int | None


def _measured(payload: dict[str, Any]) -> tuple[float | None, float | None]:
    timing = payload.get("timing")
    if not isinstance(timing, dict):
        return None, None
    elapsed = timing.get("elapsed")
    valid = isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and elapsed >= 0
    return stamp_of(timing.get("started_at")), float(elapsed) if valid else None


def _verification_runs(record: dict[str, Any]) -> list[VerificationRun] | None:
    # 終了時刻は計測した開始時刻と所要時間から求める。  # pyfltr: allow-comment
    # 計測のない旧い記録と、前の成功を使い回した記録は`record.json`の更新時刻とする。  # pyfltr: allow-comment
    try:
        directory = lane_records.integration_directory(record)
    except KeyError, TypeError:
        return None
    if not directory.is_dir():
        return []
    runs: list[VerificationRun] = []
    for path in directory.glob("verification-*/*/record.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            stamp = path.stat().st_mtime
        except OSError, UnicodeError, json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        failed = payload.get("child_exit_code") != 0 or payload.get("timed_out") is True
        started, elapsed = _measured(payload)
        reused = payload.get("reused_from") is not None
        digest = payload.get("argv_digest")
        runs.append(
            {
                "step": _STEP_DIGEST.sub("", path.parent.parent.name),
                "argv_digest": digest if isinstance(digest, str) else None,
                "started_at": started,
                "elapsed": elapsed,
                "at": stamp if reused or started is None or elapsed is None else started + elapsed,
                "failed": failed,
                "reused": reused,
            }
        )
    return sorted(runs, key=lambda item: item["at"])


def _review_count(
    lane: str, entries: list[tuple[float, str, pathlib.Path]], sessions: list[tuple[str, dict[str, Any]]]
) -> int | None:
    try:
        reports = [
            lane_report.read_report(path) for _stamp, phase, path in entries if phase in {"plan_ready", "integration_ready"}
        ]
    except OSError, UnicodeError, ValueError:
        return None
    return lane_review_rounds.count(lane, reports, sessions)


def permit_counts(state_root: pathlib.Path, lanes: set[str]) -> dict[str, int]:
    """agents_serverの会話の記録から、レーンごとに継続指示`統合許可`を送った回数を数える。  pyfltr: allow-comment

    レーン担当（`exec.subagent.md`）の会話は、起動の入力の`レーン識別子`でレーンに結び付ける。
    1行目が`統合許可`の継続指示と、文中で`統合許可。`と許可を伝えた追送を数える。担当の交代で会話が複数あれば合算する。
    記録は回ごとの時刻を持たないため、回数だけを返す。会話の記録がないレーンは結果に含めない。  pyfltr: allow-comment
    """
    found: dict[str, int] = {}
    directory = session_launchers.registry_directory(state_root)
    if not lanes or not directory.is_dir():
        return found
    markers = {lane: f"{LANE_INPUT}: {lane}" for lane in lanes}
    for path in directory.glob("*.json"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            continue
        candidates = [lane for lane, marker in markers.items() if marker in text]
        if not candidates:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        # 終了した会話は形式ごとに起動の情報を別の項目へ持つ（session_registryと同じ読み方）。  # pyfltr: allow-comment
        info = payload.get("handoff_info", payload.get("codex_resume_info", payload.get("claude_resume_info", payload)))
        if not isinstance(info, dict) or info.get("task_role") != EXEC_ROLE or not isinstance(info.get("prompt"), str):
            continue
        lane = task_documents.task_prompt_inputs(info["prompt"]).get(LANE_INPUT)
        if lane not in candidates:
            continue
        followups = info.get("followup_prompts")
        count = sum(
            1
            for item in (followups if isinstance(followups, list) else ())
            if isinstance(item, str) and item.strip() and _PERMIT_LINE.search(item.strip().splitlines()[0])
        )
        found[lane] = found.get(lane, 0) + count
    return found


def _integration_wait(ready_times: list[float], integrated_times: list[float], now: float) -> tuple[int | None, bool]:
    if not integrated_times:
        return (max(0, int(now - ready_times[0])), True) if ready_times else (None, False)
    end = integrated_times[-1]
    if pending := [stamp for stamp in ready_times if stamp > end]:
        return max(0, int(now - pending[0])), True
    floor = next((stamp for stamp in reversed(integrated_times) if stamp < end), float("-inf"))
    ready = next((stamp for stamp in ready_times if floor < stamp <= end), None)
    return (None if ready is None else max(0, int(end - ready))), False


def completed_projection(timeline: Timeline) -> Timeline:
    end = timeline["integrated_at"]
    if end is None:
        return timeline
    started, *reports = timeline["stages"]
    completed: list[Stage] = []
    ready: list[float] = []
    integrated: list[float] = []
    for stage in reports:
        at = stage["at"]
        if at is None:
            raise TypeError("報告の時刻がない")
        if at <= end:
            completed.append(stage)
            if stage["phase"] == "integration_ready":
                ready.append(at)
            if stage["phase"] == "integrated":
                integrated.append(at)
    if not integrated or end > integrated[-1]:
        integrated.append(end)
    seconds, _ = _integration_wait(ready, integrated, end)
    return {
        **timeline,
        "stages": [started, *completed],
        "ready_to_integrated_seconds": seconds if integrated else None,
        "ready_to_integrated_running": False,
    }


def integration_times(record: dict[str, Any], entries: list[tuple[float, str, pathlib.Path]], now: float) -> list[float]:
    """時刻順の統合報告に、最新の組の確定が報告より新しければその時刻を加える。 pyfltr: allow-comment"""
    reported = [stamp for stamp, phase, _path in entries if phase == "integrated" and stamp <= now]
    integration = record.get("integration")
    if not isinstance(integration, dict) or integration.get("phase") != "finalized":
        return reported
    values = integration.get("finalization_values")
    finished = stamp_of(values.get("completed_at")) if isinstance(values, dict) else None
    if finished is not None and finished <= now and (not reported or finished > reported[-1]):
        reported.append(finished)
    return reported


def collect(
    record: dict[str, Any],
    record_path: pathlib.Path,
    now: float,
    permits: dict[str, int] | None,
    entries: list[tuple[float, str, pathlib.Path]] | None = None,
    *,
    review_sessions: list[tuple[str, dict[str, Any]]] | None = None,
) -> Timeline:
    """`entries`を渡すと報告のファイルの代わりに使う（回収で報告が消えたレーン）。  pyfltr: allow-comment"""
    lane = str(record.get("lane") or "")
    entries = report_entries(record_path, lane) if entries is None else entries
    stages: list[Stage] = [{"phase": "started", "at": stamp_of(record.get("lane_started_at"))}]
    stages.extend({"phase": phase, "at": stamp} for stamp, phase, _path in entries)
    if entries:
        _stamp, phase, path = entries[-1]
        if phase == "blocked" and (kind := _reported_blocker_kind(path, record_path, lane)) is not None:
            stages[-1]["blocker_kind"] = kind
    previous: float | None = None
    for stage in stages:
        at = stage["at"]
        stage["since_previous_seconds"] = None if at is None or previous is None else max(0, int(at - previous))
        previous = at
    ready_times = [stamp for stamp, phase, _path in entries if phase == "integration_ready"]
    integrated_times = integration_times(record, entries, now)
    seconds, waiting = _integration_wait(ready_times, integrated_times, now)
    runs = _verification_runs(record)
    return {
        "stages": stages,
        "integration_ready_count": len(ready_times),
        "integrated_at": integrated_times[-1] if integrated_times else None,
        "ready_to_integrated_seconds": seconds,
        "ready_to_integrated_running": waiting,
        "integration_permits": None if permits is None else permits.get(lane),
        "verification_runs": None if runs is None else len(runs),
        "verification_failures": None if runs is None else [run["at"] for run in runs if run["failed"]],
        "verification_steps": runs,
        "review_count": None if review_sessions is None else _review_count(lane, entries, review_sessions),
    }
