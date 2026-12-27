from __future__ import annotations

import pathlib
import re
from collections.abc import Iterable, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import lane_records, lane_result, lane_stage
from agent_toolkit._atk.lane_stage import Stage
from agent_toolkit._atk.loop import (
    lane_handoffs,
    lane_review_rounds,
    lane_timeline,
    retired_lane_metrics,
    throughput,
)
from agent_toolkit._atk.wi import entry_index
from agent_toolkit._common import state_paths


def _age_seconds(timestamp: object, now: float) -> int | None:
    stamp = lane_timeline.stamp_of(timestamp)
    return None if stamp is None else max(0, int(now - stamp))


class LaneRow(TypedDict):
    lane: str
    display_lane: object
    repo: str
    base_branch: object
    registration: NotRequired[Literal["retired"]]
    stage: NotRequired[str]
    wi_count: int | None
    age_seconds: int | None
    latest_report_phase: str | None
    latest_report_age_seconds: int | None
    timeline: lane_timeline.Timeline


def _lane_reports_summary(entries: Sequence[tuple[float, str, pathlib.Path]], now: float) -> tuple[str | None, int | None]:
    if not entries:
        return None, None
    latest_stamp, latest_phase, _path = entries[-1]
    return latest_phase, max(0, int(now - latest_stamp))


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
    integrating = _stage(record) is Stage.INTEGRATING
    return wis if integrating or record.get("lane") in worker_lanes else None


def _stage(record: dict[str, Any]) -> Stage | None:
    try:
        return lane_stage.stage(record)
    except Exception:  # noqa: BLE001  # 読めない登録かWIが1件あっても、ほかのレーンの状況は示す
        return None


def _fully_processed(record: dict[str, Any]) -> bool:
    if (stage := _stage(record)) is None:
        return lane_stage.finalized(record) is not None
    return stage in lane_stage.INTEGRATED_STAGES


def _integrated_at(record: dict[str, Any], record_path: pathlib.Path, now: float) -> float | None:
    entries = lane_timeline.report_entries(record_path, str(record.get("lane") or ""))
    times = lane_timeline.integration_times(record, entries, now)
    return times[-1] if times else None


def _lane_row(
    record: dict[str, Any],
    record_path: pathlib.Path,
    lane_wis: list[str] | None,
    now: float,
    reviews: dict[str, list[tuple[str, dict[str, Any]]]],
) -> LaneRow:
    lane_name = str(record.get("lane") or "")
    repo_raw = str(record.get("repo") or "")
    entries = [entry for entry in lane_timeline.report_entries(record_path, lane_name) if entry[0] <= now]
    latest_phase, latest_age = _lane_reports_summary(entries, now)
    return {
        "lane": lane_name,
        "display_lane": record.get("display_lane"),
        "repo": pathlib.Path(repo_raw).name if repo_raw else "",
        "base_branch": record.get("base_branch"),
        "stage": str(_stage(record) or "段階を読めない"),
        "wi_count": len(lane_wis) if isinstance(lane_wis, list) else None,
        "age_seconds": _age_seconds(record.get("lane_started_at"), now),
        "latest_report_phase": latest_phase,
        "latest_report_age_seconds": latest_age,
        "timeline": lane_timeline.collect(record, record_path, now, entries, review_sessions=reviews.get(lane_name, [])),
    }


_EVENT_REPORT = re.compile(r"^報告: (\S+\.json)\s*$", re.MULTILINE)
_EVENT_SCAN_SECONDS = retired_lane_metrics.RETENTION_SECONDS


def _event_report_entries(directory: pathlib.Path, now: float) -> dict[str, list[tuple[float, str, pathlib.Path]]]:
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
            if (parsed := lane_result.parse_report_name(report)) is not None and parsed[1] / 1_000_000_000 <= now:
                found.setdefault(parsed[0], set()).add((parsed[1] / 1_000_000_000, parsed[2], report))
    return {lane: sorted(entries, key=lambda item: item[0]) for lane, entries in found.items()}


def _latest(*moments: float | None) -> float | None:
    return max((moment for moment in moments if moment is not None), default=None)


def _in_window(moment: float | None, now: float) -> bool:
    return moment is not None and now - throughput.WINDOW < moment <= now


def _handed(record: dict[str, Any], handed: dict[str, lane_handoffs.Entered]) -> lane_handoffs.Entered | None:
    """同じ識別子で作り直したレーンに、前のレーンの取り込みを付けない。 pyfltr: allow-comment(判断の理由)"""
    found = handed.get(str(record.get("lane") or ""))
    started = lane_timeline.stamp_of(record.get("lane_started_at"))
    return None if found is None or started is not None and found.at < started else found


def _retired_row(
    lane: str, entries: list[tuple[float, str, pathlib.Path]], now: float, handed: lane_handoffs.Entered | None
) -> LaneRow:
    integrated = [entry for entry in entries if entry[1] == "integrated"]
    if handed is not None and all(entry[0] <= handed.at for entry in integrated):
        saved = retired_lane_metrics.read_handoff(entries, now, handed.branch)
    else:
        saved = retired_lane_metrics.read(integrated, now)
    metrics = saved[0] if saved is not None else None
    started = metrics.started_at if metrics is not None else None
    if saved is not None:
        report = saved[1]
        delivered = next(stamp for stamp, _phase, path in entries if path == report)
        entries = [
            entry
            for entry in entries
            if entry[2].parent == report.parent and (started is None or entry[0] >= started) and entry[0] <= delivered
        ]
    latest_stamp, latest_phase, _path = entries[-1]
    timeline = lane_timeline.collect({"lane": lane, "lane_started_at": started}, pathlib.Path(), now, entries)
    if metrics is not None:
        timeline.update(
            verification_runs=metrics.verification_runs,
            verification_failures=metrics.verification_failures,
            verification_steps=None,
            review_count=metrics.review_count,
        )
    timeline["integrated_at"] = _latest(timeline["integrated_at"], handed.at if handed else None)
    wi_count = handed.wi_count if handed else None
    return {
        "lane": lane,
        "display_lane": None,
        "repo": "",
        "base_branch": None,
        "registration": "retired",
        "wi_count": metrics.wi_count if metrics is not None else wi_count,
        "age_seconds": _age_seconds(started, now),
        "latest_report_phase": latest_phase,
        "latest_report_age_seconds": max(0, int(now - latest_stamp)),
        "timeline": timeline,
    }


def _collect_lanes(
    supervisor_id: object,
    now: float,
    directory: pathlib.Path | None = None,
    entries: Iterable[entry_index.IndexedEntry] = (),
) -> tuple[list[LaneRow] | None, list[LaneRow] | None]:
    try:
        registrations = lane_records.list_resources()
    except OSError, ValueError:
        return None, None
    if registrations.get("errors"):
        return None, None
    callers = frozenset({supervisor_id}) if isinstance(supervisor_id, str) and supervisor_id else frozenset()
    handed = lane_handoffs.entered(entries, now)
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
        lane_handed = _handed(record, handed)
        lane_wis = _active_wis(record, callers, sessions.supervisor_lanes) if callers else None
        if _fully_processed(record) or lane_wis is None and lane_handed is not None:
            finished = _latest(_integrated_at(record, record_path, now), lane_handed.at if lane_handed else None)
            if finished is not None and _in_window(finished, now):
                integrated.append((record, record_path, _allocated_wis(record), finished))
            continue
        if lane_wis is None:
            continue
        active.append((record, record_path, lane_wis))
    retired = {
        lane: reports
        for lane, reports in (_event_report_entries(directory, now) if directory is not None else {}).items()
        if lane not in registered
        and (
            any(phase == "integrated" and _in_window(stamp, now) for stamp, phase, _path in reports)
            or lane in handed
            and _in_window(handed[lane].at, now)
        )
    }
    reviews = sessions.reviews
    lanes = [_lane_row(record, path, wis, now, reviews) for record, path, wis in active]
    for row, (record, _path, _wis) in zip(lanes, active, strict=True):
        if (lane_handed := _handed(record, handed)) is not None:
            row["timeline"]["integrated_at"] = _latest(row["timeline"]["integrated_at"], lane_handed.at)
    lanes.sort(key=lambda item: (item["age_seconds"] is None, -(item["age_seconds"] or 0), item["lane"]))
    recent = [row for row in lanes if _in_window(row["timeline"]["integrated_at"], now)]
    for record, path, wis, finished in integrated:
        row = _lane_row(record, path, wis, now, reviews)
        row["timeline"]["integrated_at"] = finished
        recent.append(row)
    recent.extend(_retired_row(lane, reports, now, handed.get(lane)) for lane, reports in retired.items())
    recent.sort(key=lambda item: (-(item["timeline"]["integrated_at"] or 0), item["lane"]))
    completed: list[LaneRow] = [{**row, "timeline": lane_timeline.completed_projection(row["timeline"])} for row in recent]
    return lanes, completed
