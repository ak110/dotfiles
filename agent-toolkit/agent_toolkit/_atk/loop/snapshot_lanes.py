"""process-loopのsnapshotが示すレーンの行（稼働中と、直近に統合した分）の集計。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import pathlib
import re
from collections.abc import Sequence
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import lane_records, lane_report
from agent_toolkit._atk.loop import (
    lane_review_rounds,
    lane_timeline,
    retired_lane_metrics,
)
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._common import state_paths


def _age_seconds(timestamp: object, now: float) -> int | None:
    if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
        if float(timestamp) <= 0:
            return None
        return max(0, int(now - float(timestamp)))
    if isinstance(timestamp, str) and timestamp:
        try:
            parsed = datetime.datetime.fromisoformat(timestamp)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.UTC)
        return max(0, int(now - parsed.timestamp()))
    return None


class LaneRow(TypedDict):
    lane: str
    display_lane: object
    repo: str
    base_branch: object
    registration: NotRequired[Literal["retired"]]
    wi_count: int | None
    age_seconds: int | None
    latest_report_phase: str | None
    latest_report_age_seconds: int | None
    integration_ready: bool
    integration_ready_count: int | None
    timeline: lane_timeline.Timeline


def _lane_reports_summary(entries: Sequence[tuple[float, str, pathlib.Path]], now: float) -> tuple[str | None, int | None, int]:
    if not entries:
        return None, None, 0
    latest_stamp, latest_phase, _path = entries[-1]
    ready_count = sum(phase == "integration_ready" for _stamp, phase, _path in entries)
    return latest_phase, max(0, int(now - latest_stamp)), ready_count


def _allocated_wis(record: dict[str, Any]) -> list[str] | None:
    try:
        return list(lane_records.allocation(dict(record))["lane_wis"])
    except Exception:  # noqa: BLE001  # 割当を読めない登録は件数を未確認とする
        return None


def _active_wis(record: dict[str, Any], callers: frozenset[str], worker_lanes: set[str]) -> list[str] | None:
    try:
        ownership, wis = lane_records.lane_wi_ownership(record, callers)
    except Exception:  # noqa: BLE001  # 割当を読めない登録は持ち主を判定できないので数えない
        return None
    if ownership != "unleased":
        return wis if ownership == "owned" else None
    integration = record.get("integration")
    integrating = isinstance(integration, dict) and integration.get("phase") != "finalized"
    return wis if integrating or record.get("lane") in worker_lanes else None


def _fully_processed(record: dict[str, Any]) -> bool:
    """統合を終え、割当の全WIを処置したレーンかを返す。部分統合の後も作業が続くレーンは偽とする。

    割当を読めない登録は、統合段階だけで判定する。  pyfltr: allow-comment
    """
    try:
        return bool(lane_records.allocation(dict(record))["integrated"])
    except Exception:  # noqa: BLE001  # 割当を読めない登録は持ち主も判定できないため、統合段階で振り分ける
        return (record.get("integration") or {}).get("phase") == "finalized"


def _integrated_at(record: dict[str, Any], record_path: pathlib.Path, now: float) -> float | None:
    entries = lane_timeline.report_entries(record_path, str(record.get("lane") or ""))
    times = lane_timeline.integration_times(record, entries, now)
    return times[-1] if times else None


def _lane_row(
    record: dict[str, Any],
    record_path: pathlib.Path,
    lane_wis: list[str] | None,
    now: float,
    permits: dict[str, int] | None,
    reviews: dict[str, list[tuple[str, dict[str, Any]]]],
) -> LaneRow:
    lane_name = str(record.get("lane") or "")
    repo_raw = str(record.get("repo") or "")
    entries = [entry for entry in lane_timeline.report_entries(record_path, lane_name) if entry[0] <= now]
    latest_phase, latest_age, ready_count = _lane_reports_summary(entries, now)
    return {
        "lane": lane_name,
        "display_lane": record.get("display_lane"),
        "repo": pathlib.Path(repo_raw).name if repo_raw else "",
        "base_branch": record.get("base_branch"),
        "wi_count": len(lane_wis) if isinstance(lane_wis, list) else None,
        "age_seconds": _age_seconds(record.get("lane_started_at"), now),
        "latest_report_phase": latest_phase,
        "latest_report_age_seconds": latest_age,
        "integration_ready": latest_phase == "integration_ready",
        "integration_ready_count": ready_count,
        "timeline": lane_timeline.collect(
            record, record_path, now, permits, entries, review_sessions=reviews.get(lane_name, [])
        ),
    }


def _permit_counts(lanes: set[str]) -> dict[str, int] | None:
    try:
        return lane_timeline.permit_counts(state_paths.state_dir(), lanes)
    except OSError:
        return None


_EVENT_REPORT = re.compile(r"^報告: (\S+\.json)\s*$", re.MULTILINE)
# 回収済みのレーンの段階を探すevents/の範囲。直近3時間に統合したレーンの起動と計画の報告まで含める。  pyfltr: allow-comment
_EVENT_SCAN_SECONDS = retired_lane_metrics.RETENTION_SECONDS


def _event_report_entries(directory: pathlib.Path, now: float) -> dict[str, list[tuple[float, str, pathlib.Path]]]:
    """スーパーバイザーがコピーした担当の返却（`events/`）の「報告:」の行から、レーンごとの段階の時刻を返す。
    pyfltr: allow-comment

    レーンを回収すると所有登録と報告のファイルが消えるが、返却のコピーは保持期間まで残る。
    報告のファイル名がレーン・時刻・段階を持つため、ファイルが消えた後も段階を復元できる。
    """
    found: dict[str, set[tuple[float, str, pathlib.Path]]] = {}
    try:
        paths = list((directory / "events").glob("*.md"))
    except OSError:
        return {}
    for path in paths:
        try:
            if path.stat().st_mtime < now - _EVENT_SCAN_SECONDS:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _EVENT_REPORT.finditer(text):
            report = pathlib.Path(match.group(1))
            if (parsed := lane_report.parse_report_name(report)) is not None and parsed[1] / 1_000_000_000 <= now:
                found.setdefault(parsed[0], set()).add((parsed[1] / 1_000_000_000, parsed[2], report))
    return {lane: sorted(entries, key=lambda item: item[0]) for lane, entries in found.items()}


def _retired_row(
    lane: str, entries: list[tuple[float, str, pathlib.Path]], now: float, permits: dict[str, int] | None
) -> LaneRow:
    """所有登録が回収されたレーンの行。  pyfltr: allow-comment

    同じ統合報告の回収時点の集計を読み、記録がない時は従来の表示を保つ。
    """
    saved = retired_lane_metrics.read(entries, now)
    metrics = saved[0] if saved is not None else None
    started = metrics.started_at if metrics is not None else None
    if saved is not None:
        report_directory = saved[1]
        entries = [
            entry for entry in entries if entry[2].parent == report_directory and (started is None or entry[0] >= started)
        ]
    latest_stamp, latest_phase, _path = entries[-1]
    timeline = lane_timeline.collect({"lane": lane, "lane_started_at": started}, pathlib.Path(), now, permits, entries)
    # 統合準備の報告が残らないときは、統合準備とレビューの回数を0回でなく未記録とする。  # pyfltr: allow-comment
    ready_count: int | None = sum(phase == "integration_ready" for _stamp, phase, _path in entries) or None
    if ready_count is None:
        timeline["integration_ready_count"] = None
        timeline["review_count"] = None
    if metrics is not None:
        timeline.update(
            verification_runs=metrics.verification_runs,
            verification_failures=metrics.verification_failures,
            verification_steps=None,
            review_count=metrics.review_count,
        )
    return {
        "lane": lane,
        "display_lane": None,
        "repo": "",
        "base_branch": None,
        "registration": "retired",
        "wi_count": metrics.wi_count if metrics is not None else None,
        "age_seconds": _age_seconds(started, now),
        "latest_report_phase": latest_phase,
        "latest_report_age_seconds": max(0, int(now - latest_stamp)),
        "integration_ready": latest_phase == "integration_ready",
        "integration_ready_count": ready_count,
        "timeline": timeline,
    }


def _collect_lanes(
    supervisor_id: object, now: float, directory: pathlib.Path | None = None
) -> tuple[list[LaneRow] | None, list[LaneRow] | None]:
    # 統合を終えたレーンは割当のWIのリースを返していて持ち主を判定できないため、登録をすべて数える。  # pyfltr: allow-comment
    try:
        registrations = lane_records.list_resources()
    except OSError, ValueError:
        return None, None
    if registrations.get("errors"):
        # 読めない登録は持ち主を判定できず、本数を確定できないので取得不能とする。  # pyfltr: allow-comment
        return None, None
    callers = frozenset({supervisor_id}) if isinstance(supervisor_id, str) and supervisor_id else frozenset()
    active: list[tuple[dict[str, Any], pathlib.Path, list[str]]] = []
    integrated: list[tuple[dict[str, Any], pathlib.Path, list[str] | None, float]] = []
    registered = {
        str(row["record"].get("lane") or "") for row in registrations.get("records", ()) if isinstance(row.get("record"), dict)
    }
    sessions = lane_review_rounds.collect_sessions(
        state_paths.state_dir(), registered, supervisor_id if isinstance(supervisor_id, str) else None
    )
    for row in registrations.get("records", ()):
        record = row.get("record")
        record_path_raw = row.get("record_path")
        if not isinstance(record, dict) or not isinstance(record_path_raw, (str, pathlib.Path)):
            continue
        if record.get("ready") is not True or lane_records.recovered(record):
            continue
        record_path = pathlib.Path(record_path_raw)
        if _fully_processed(record):
            finished = _integrated_at(record, record_path, now)
            if finished is not None and now - process_loop_status.WINDOW < finished <= now:
                integrated.append((record, record_path, _allocated_wis(record), finished))
            continue
        if not callers:
            continue
        if (lane_wis := _active_wis(record, callers, sessions.supervisor_lanes)) is None:
            continue
        active.append((record, record_path, lane_wis))
    retired = {
        lane: entries
        for lane, entries in (_event_report_entries(directory, now) if directory is not None else {}).items()
        if lane not in registered
        and any(phase == "integrated" and now - process_loop_status.WINDOW < stamp <= now for stamp, phase, _path in entries)
    }
    live_names = {str(record.get("lane") or "") for record, *_ in (*active, *integrated)}
    permits = _permit_counts(live_names | set(retired))
    reviews = sessions.reviews
    lanes = [_lane_row(record, path, wis, now, permits, reviews) for record, path, wis in active]
    lanes.sort(key=lambda item: (item["age_seconds"] is None, -(item["age_seconds"] or 0), item["lane"]))
    recent = [
        row
        for row in lanes
        if (finished := row["timeline"]["integrated_at"]) is not None and now - process_loop_status.WINDOW < finished <= now
    ]
    for record, path, wis, finished in integrated:
        row = _lane_row(record, path, wis, now, permits, reviews)
        row["timeline"]["integrated_at"] = finished
        recent.append(row)
    recent.extend(_retired_row(lane, entries, now, permits) for lane, entries in retired.items())
    recent.sort(key=lambda item: (-(item["timeline"]["integrated_at"] or 0), item["lane"]))
    completed: list[LaneRow] = [{**row, "timeline": lane_timeline.completed_projection(row["timeline"])} for row in recent]
    return lanes, completed
