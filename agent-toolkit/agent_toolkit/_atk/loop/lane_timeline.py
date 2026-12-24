from __future__ import annotations

import json
import pathlib
import re
from typing import Any, NotRequired, TypedDict

from agent_toolkit._atk import lane_records, lane_result
from agent_toolkit._atk.loop import lane_review_rounds
from agent_toolkit._common import display_time

_STEP_DIGEST = re.compile(r"-[0-9a-f]{8}$")


def stamp_of(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if float(value) > 0 else None
    parsed = display_time.parse_or_utc(value)
    return None if parsed is None else parsed.timestamp()


def report_entries(record_path: pathlib.Path, lane: str) -> list[tuple[float, str, pathlib.Path]]:
    directory = lane_result.reports_directory(record_path)
    if not directory.is_dir():
        return []
    entries = []
    for path in directory.glob(f"{lane}-*.json"):
        parsed = lane_result.parse_report_name(path)
        if parsed is not None and parsed[0] == lane:
            entries.append((parsed[1] / 1_000_000_000, parsed[2], path))
    return sorted(entries, key=lambda item: item[0])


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
    since_previous_seconds: NotRequired[int | None]


class Timeline(TypedDict):
    stages: list[Stage]
    integrated_at: float | None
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


def completed_projection(timeline: Timeline) -> Timeline:
    end = timeline["integrated_at"]
    if end is None:
        return timeline
    started, *reports = timeline["stages"]
    return {**timeline, "stages": [started, *(stage for stage in reports if stage["at"] is not None and stage["at"] <= end)]}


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
    entries: list[tuple[float, str, pathlib.Path]] | None = None,
    *,
    review_sessions: list[tuple[str, dict[str, Any]]] | None = None,
) -> Timeline:
    """`entries`を渡すと報告のファイルの代わりに使う（回収で報告が消えたレーン）。  pyfltr: allow-comment"""
    lane = str(record.get("lane") or "")
    entries = report_entries(record_path, lane) if entries is None else entries
    stages: list[Stage] = [{"phase": "started", "at": stamp_of(record.get("lane_started_at"))}]
    stages.extend({"phase": phase, "at": stamp} for stamp, phase, _path in entries)
    previous: float | None = None
    for stage in stages:
        at = stage["at"]
        stage["since_previous_seconds"] = None if at is None or previous is None else max(0, int(at - previous))
        previous = at
    integrated_times = integration_times(record, entries, now)
    runs = _verification_runs(record)
    return {
        "stages": stages,
        "integrated_at": integrated_times[-1] if integrated_times else None,
        "verification_runs": None if runs is None else len(runs),
        "verification_failures": None if runs is None else [run["at"] for run in runs if run["failed"]],
        "verification_steps": runs,
        "review_count": None if review_sessions is None else lane_review_rounds.count(review_sessions),
    }
