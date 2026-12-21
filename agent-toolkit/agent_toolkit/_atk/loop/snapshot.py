from __future__ import annotations

import datetime
import json
import pathlib
import re
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import lane_records, lane_report, status_resources
from agent_toolkit._atk.loop import (
    judgment,
    lane_review_rounds,
    lane_timeline,
    merge_wait,
    periodic,
    release_items,
    retired_lane_metrics,
    runner,
    state_file,
    supervisor_records,
)
from agent_toolkit._atk.serve import entry_index, process_loop_status
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import lease, listing_candidates
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi import uwi_scan as wi_uwi_scan
from agent_toolkit._common import display_time, state_paths
from agent_toolkit._common import private_notes as wi_private_notes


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


class OverdueJob(TypedDict):
    job: str
    overdue_seconds: int
    delivered_unperformed: bool


class HeldWake(TypedDict):
    delivery_id: object
    session: object
    items: list[object]
    reason: str


class SupervisorSummary(TypedDict):
    running: bool
    host: str
    orchestrator: object
    generation: object
    supervisor_id: object
    last_wake_at: float | None
    last_wake_age_seconds: int | None
    pending_count: int
    held_wakes: list[HeldWake]
    oldest_pending_age_seconds: int | None
    overdue_periodic: list[OverdueJob] | None
    periodic_in_flight: list[str] | None


class Window(TypedDict):
    adopted_total: int | None
    adopted_non_merge: int | None
    added: int | None
    rotations: int | None


class Unassigned(TypedDict):
    count: int
    oldest: str | None


class QueueSummary(TypedDict):
    ready: int
    ready_inbox: int
    backlog_regular: int | None
    unassigned: dict[str, Unassigned] | None
    merge_wait_entries: dict[str, str] | None
    merge: dict[str, int]
    hold: int
    cooldown: int
    unanswered_uwi: int


class VerificationQueue(TypedDict):
    capacity: int
    waiting: int
    oldest_wait_seconds: int


class CpuLoad(TypedDict):
    load1: float
    cpus: int


class Resources(TypedDict):
    verification_queue: VerificationQueue | None
    cpu_load: CpuLoad | None


class Snapshot(TypedDict):
    at: float
    target_non_merge_3h: int
    backlog_non_merge_3h: int | None
    verdict_non_merge_3h: process_loop_status.Verdict | None
    supervisor: SupervisorSummary
    windows: dict[str, Window]
    queue: QueueSummary | None
    next_release: dict[str, list[release_items.ReleaseItem]] | None
    lanes: list[LaneRow] | None
    recent_integrated_lanes: list[LaneRow] | None
    resources: Resources


def history(notes: pathlib.Path, now: float, *, revision: str = "HEAD") -> process_loop_status.History | None:
    """新規・採用の時刻を、process-loop画面の状況欄と同じ`process_loop_status._history`で読む。

    採用件数の定義を画面・`atk wi process-loop status`と一致させるため、履歴の読み方を写さない。
    private-notesがGitの作業ツリーでなければ、親のリポジトリを読まないよう未確認とする。  pyfltr: allow-comment
    """
    if not (notes / ".git").exists():
        return None
    return process_loop_status._history(notes, now, revision=revision)  # noqa: SLF001


def _adoptions(
    now: float, history: process_loop_status.History | None
) -> dict[str, process_loop_status.ThroughputWindow] | None:
    """画面と同じ採用数を求める。配分用に読んだキューを着手可能件数のためだけに再走査しない。  pyfltr: allow-comment"""
    if history is None:
        return None
    counts = process_loop_status._throughput(history, None, now)  # noqa: SLF001
    short, long = counts["windows"]
    return {"30m": short, "3h": long}


def _rotation_times(state: Mapping[str, Any] | None) -> list[float] | None:
    if state is None:
        return None
    rows = state.get("orchestrators")
    if not isinstance(rows, list):
        return []
    result: list[float] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        if row.get("predecessor"):
            stamp = row.get("started_at")
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                result.append(float(stamp))
    return result


def _count_window(times: Sequence[float] | None, now: float, window: int) -> int | None:
    return None if times is None else sum(now - window < stamp <= now for stamp in times)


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


def scan_entries(notes: pathlib.Path, *, cache_path: pathlib.Path | None = None) -> list[entry_index.IndexedEntry] | None:
    if not notes.is_dir():
        return None
    try:
        index = entry_index.EntryIndex(notes, cache_path=cache_path, verify_content=True)
        entries, warnings = index.scan(wi_constants.WI_STATES)
    except OSError, ValueError:
        return None
    return None if warnings else entries


def scan_queue(
    notes: pathlib.Path,
    now: float,
    entries: list[entry_index.IndexedEntry] | None,
    *,
    include_backlog: bool = True,
    actionable: set[str] | None = None,
) -> QueueSummary | None:
    if entries is None:
        return None
    now_utc = datetime.datetime.fromtimestamp(now, tz=datetime.UTC)
    try:
        resolver_cache: dict[str, str | None] = {}
        snapshot = wi_readiness.snapshot_from_index(entries, resolver_cache=resolver_cache)
        readiness = wi_readiness.calculate_readiness(
            notes,
            None,
            now=now_utc,
            snapshot=snapshot,
            branch_settings=wi_branches.registry(),
            resolver_cache=resolver_cache,
        )
    except OSError, ValueError:
        return None
    ready_set = listing_candidates.selection_names(snapshot, readiness)
    if actionable is not None:
        actionable.update(ready_set.intersection(readiness.ready))
    merge_counts: Counter[str] = Counter()
    lanes = judgment.lane_wis()
    assigned = {name for names in (lanes or {}).values() for name in names}
    candidates: dict[str, list[str]] = {"通常": [], "マージ用": [], "回答済みUWI": []}
    merge_wait_entries: dict[str, str] = {}
    ready_count = 0
    ready_inbox_count = 0
    hold_count = 0
    unanswered_uwi = 0
    for row in entries:
        if row.state not in wi_constants.WI_ACTIVE_STATES:
            continue
        is_ready = row.path.name in ready_set
        if is_ready:
            ready_count += 1
            ready_inbox_count += row.state == "inbox"
        if row.kind == wi_constants.WI_TYPE_AWI:
            if row.state == "hold":
                hold_count += 1
            if row.state == "inbox" and is_ready and row.path.name not in assigned:
                branch = wi_filters.merge_branch(row.kind, row.metadata)
                if branch is None:
                    candidates["通常"].append(row.path.name)
                elif row.path.name in readiness.ready:
                    candidates["マージ用"].append(row.path.name)
                    merge_wait_entries[row.path.name] = branch
            if row.metadata.get("merge_branch"):
                if row.state == "inbox" and is_ready:
                    merge_counts["ready"] += 1
                elif row.state in {"hold", "processing"}:
                    merge_counts[row.state] += 1
        elif row.kind == wi_constants.WI_TYPE_UWI and is_ready and row.state == "inbox" and row.path.name not in assigned:
            candidates["回答済みUWI"].append(row.path.name)
        elif (
            row.kind == wi_constants.WI_TYPE_UWI
            and not wi_uwi_scan.is_report(row.text)
            and not wi_uwi_scan.is_uwi_answered(row.text)
        ):
            unanswered_uwi += 1
    rows = [
        {
            "filename": row.path.name,
            "kind": row.kind,
            "state": row.state,
            "ready": row.path.name in ready_set,
            "merge_branch": bool(row.metadata.get("merge_branch")),
            "depends_on": row.metadata.get("depends_on"),
            "cooldown_until": row.metadata.get("cooldown_until"),
        }
        for row in entries
        if row.state in wi_constants.WI_ACTIVE_STATES
    ]
    return {
        # readyは処理中の項目も数え、ready_inboxは未着手（inbox）の項目だけを数える。  pyfltr: allow-comment
        "ready": ready_count,
        "ready_inbox": ready_inbox_count,
        "backlog_regular": (
            process_loop_status.backlog_of(notes, rows, None if lanes is None else assigned, now) if include_backlog else None
        ),
        "unassigned": None
        if lanes is None
        else {kind: {"count": len(names), "oldest": min(names, default=None)} for kind, names in candidates.items()},
        "merge_wait_entries": None if lanes is None else merge_wait_entries,
        "merge": {key: merge_counts[key] for key in ("ready", "hold", "processing")},
        "hold": hold_count,
        "cooldown": len(readiness.cooldown_pending),
        "unanswered_uwi": unanswered_uwi,
    }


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


def _pending_item_timestamp(item: Mapping[str, Any]) -> float | None:
    queued = item.get("queued_at")
    if isinstance(queued, (int, float)) and not isinstance(queued, bool) and float(queued) > 0:
        return float(queued)
    raw_at = item.get("at")
    if isinstance(raw_at, (int, float)) and not isinstance(raw_at, bool) and float(raw_at) > 0:
        return float(raw_at)
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id.startswith("msg-"):
        stamp_part = item_id.removeprefix("msg-").partition("-")[0]
        if stamp_part.isdigit():
            return int(stamp_part) / 1_000_000_000
    body = item.get("body")
    if isinstance(body, str) and body:
        try:
            return pathlib.Path(body).stat().st_mtime
        except OSError:
            return None
    return None


def _float_map(raw: object) -> dict[str, float]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(key): float(value) for key, value in raw.items() if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


def _periodic_flights(state: Mapping[str, Any]) -> list[dict[str, float | None]]:
    attempts = state.get("wake_attempts")
    return [
        {str(key): value for key, value in attempt["periodic"].items()}
        for attempt in (attempts.values() if isinstance(attempts, Mapping) else ())
        if isinstance(attempt, Mapping) and isinstance(attempt.get("periodic"), Mapping)
    ]


def _overdue_periodic(done: Mapping[str, float], state: Mapping[str, Any], now: float) -> list[OverdueJob]:
    """単独で起こす期限を過ぎた定期の仕事と、その期限からの経過秒。

    スーパーバイザーの配送と同じ`periodic.due_jobs`で判定し、未達の伝言が0件でも定期の起こしの遅れを監査が区別できるようにする。
    pyfltr: allow-comment
    """
    origin = state.get("periodic_origin")
    sent = _float_map(state.get("periodic_sent"))
    due = periodic.due_jobs(
        done,
        sent,
        float(origin) if isinstance(origin, (int, float)) and not isinstance(origin, bool) else None,
        _periodic_flights(state),
        now,
        pressed=lambda: process_loop_status.claude_quota_pressed(now),
    )
    # 動かしているコマンドと、渡す項目になったコマンドの結果は、起動の遅れではない。  # pyfltr: allow-comment
    runs, pending = state.get("periodic_runs"), state.get("pending")
    advancing = {*(runs if isinstance(runs, Mapping) else ())} | {
        item.get("periodic") for item in (pending if isinstance(pending, list) else ()) if isinstance(item, Mapping)
    }
    return [
        {
            "job": item.job.key,
            "overdue_seconds": max(0, int(now - item.standalone_at)),
            # 配送済みで実施の記録がない仕事は、届いていない仕事と区別する（期限は再通知の期限）。  pyfltr: allow-comment
            "delivered_unperformed": item.job.key in sent and (item.last is None or sent[item.job.key] > item.last),
        }
        for item in due
        if item.standalone_at is not None and item.job.key not in advancing
    ]


def _periodic_in_flight(done: Mapping[str, float], state: Mapping[str, Any]) -> list[str]:
    """今回の期日の分を配送の成否の照会中の伝言が運ぶ定期の仕事。`overdue_periodic`から除かれる仕事と一致する。

    前回の実施より前の回を運ぶ照会は今回の期日を覆わないため含めない（`periodic.due_jobs`と同じ扱い）。
    pyfltr: allow-comment
    """
    return sorted({key for flight in _periodic_flights(state) for key, value in flight.items() if value == done.get(key)})


def _supervisor_summary(directory: pathlib.Path, state: Mapping[str, Any] | None, now: float) -> SupervisorSummary:
    pending = (state or {}).get("pending")
    attempts = (state or {}).get("wake_attempts")
    held: list[HeldWake] = [
        {"delivery_id": ident, "session": entry.get("session"), "items": entry["items"], "reason": "受理・未配送の確証待ち"}
        for ident, entry in (attempts.items() if isinstance(attempts, Mapping) else ())
        if isinstance(entry, Mapping) and isinstance(entry.get("items"), list)
    ]
    excluded = {key for row in held for key in row["items"] if isinstance(key, str)}
    waiting = [
        item
        for item in (pending if isinstance(pending, list) else ())
        if isinstance(item, Mapping) and supervisor_records.deliverable(item) and item.get("id") not in excluded
    ]
    pending_times = [stamp for item in waiting if (stamp := _pending_item_timestamp(item)) is not None]
    oldest_pending = max(0, int(now - min(pending_times))) if pending_times else None
    done = periodic.read_observed(directory)
    raw_wake = (state or {}).get("last_wake_at")
    last_wake = (
        float(raw_wake) if isinstance(raw_wake, (int, float)) and not isinstance(raw_wake, bool) and raw_wake > 0 else None
    )
    return {
        "running": state_file.is_running(directory),
        "host": lease.host_name(),
        "orchestrator": (state or {}).get("orchestrator"),
        "generation": (state or {}).get("generation"),
        "supervisor_id": (state or {}).get("supervisor_id"),
        "last_wake_at": last_wake,
        "last_wake_age_seconds": _age_seconds(last_wake, now),
        "pending_count": len(waiting),
        "held_wakes": held,
        "oldest_pending_age_seconds": oldest_pending,
        # 状態か実施の記録を読めないときは期限超過を判定できずNoneにし、空の配列（超過なし）と区別する。  pyfltr: allow-comment
        "overdue_periodic": None if state is None or done is None else _overdue_periodic(done, state, now),
        "periodic_in_flight": None if state is None or done is None else _periodic_in_flight(done, state),
    }


def collect(
    directory: pathlib.Path | None = None,
    private_notes: pathlib.Path | None = None,
    *,
    now: float | None = None,
    cache_path: pathlib.Path | None = None,
) -> Snapshot:
    resolved_now = time.time() if now is None else float(now)
    resolved_dir = runner.root() if directory is None else directory
    resolved_notes = wi_private_notes.default_private_notes() if private_notes is None else private_notes
    state = state_file.read(resolved_dir)
    supervisor = _supervisor_summary(resolved_dir, state, resolved_now)
    entries = scan_entries(resolved_notes, cache_path=cache_path)
    queue = scan_queue(resolved_notes, resolved_now, entries)
    changes = history(resolved_notes, resolved_now)
    rotations = _rotation_times(state)
    added_times = None if changes is None else [float(stamp) for stamp in changes[0].values()]
    adoptions = _adoptions(resolved_now, changes)

    windows: dict[str, Window] = {
        label: {
            "adopted_total": None if adoptions is None else adoptions[label]["adopted"],
            "adopted_non_merge": None if adoptions is None else adoptions[label]["adopted_regular"],
            "added": _count_window(added_times, resolved_now, duration),
            "rotations": _count_window(rotations, resolved_now, duration),
        }
        for label, duration in (("30m", process_loop_status.INTERVAL), ("3h", process_loop_status.WINDOW))
    }

    lanes, recent_integrated = _collect_lanes(supervisor["supervisor_id"], resolved_now, resolved_dir)
    pressure = status_resources.queue_pressure(resolved_now)
    load = status_resources.load_pressure()
    return {
        "at": resolved_now,
        "target_non_merge_3h": process_loop_status.TARGET_REGULAR_3H,
        "backlog_non_merge_3h": None if queue is None else queue["backlog_regular"],
        "verdict_non_merge_3h": process_loop_status.verdict(
            windows["3h"]["adopted_non_merge"], None if queue is None else queue["backlog_regular"]
        ),
        "supervisor": supervisor,
        "windows": windows,
        "queue": queue,
        "next_release": None if entries is None else release_items.collect(entries),
        "lanes": lanes,
        "recent_integrated_lanes": recent_integrated,
        "resources": {
            "verification_queue": (
                None
                if pressure is None
                else {"capacity": pressure[0], "waiting": pressure[1], "oldest_wait_seconds": int(pressure[2])}
            ),
            "cpu_load": None if load is None else {"load1": load[0], "cpus": load[1]},
        },
    }


def _fmt_duration(seconds: int | None) -> str:
    if seconds is None:
        return "不明"
    if seconds < 60:
        return f"{seconds}秒"
    minutes, rem = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}分{rem}秒" if rem else f"{minutes}分"
    hours, rem_min = divmod(minutes, 60)
    return f"{hours}時間{rem_min}分" if rem_min else f"{hours}時間"


def _fmt_age(seconds: int | None) -> str:
    return "不明" if seconds is None else f"{_fmt_duration(seconds)}前"


def _fmt_count(value: int | None, unit: str) -> str:
    return "不明" if value is None else f"{value}{unit}"


UNRECORDED = "未記録"
_PHASE_LABELS = {"started": "起動"}


def _fmt_clock(stamp: float | None) -> str:
    return display_time.format_display_time(stamp, unknown=UNRECORDED)


def _fmt_or_unrecorded(seconds: int | None) -> str:
    return UNRECORDED if seconds is None else _fmt_duration(seconds)


def _timeline_lines(timeline: lane_timeline.Timeline) -> list[str]:
    steps = []
    for index, stage in enumerate(timeline["stages"]):
        label = _PHASE_LABELS.get(stage["phase"], stage["phase"])
        if kind := stage.get("blocker_kind"):
            label = f"{label} ({kind})"
        text = f"{label} {_fmt_clock(stage['at'])}"
        if index:
            text += f"(+{_fmt_or_unrecorded(stage['since_previous_seconds'])})"
        steps.append(text)
    if len(steps) == 1:
        steps.append(f"報告 {UNRECORDED}")
    wait = timeline["ready_to_integrated_seconds"]
    if wait is None:
        wait_text = f"統合準備から統合まで {UNRECORDED}（統合準備の報告なし）"
    elif timeline["ready_to_integrated_running"]:
        wait_text = f"統合準備から現在まで {_fmt_duration(wait)}（未統合）"
    else:
        wait_text = f"統合準備から統合まで {_fmt_duration(wait)}"
    permits = timeline["integration_permits"]
    permit_text = f"統合許可 {UNRECORDED}" if permits is None else f"統合許可 {permits}回（各回の時刻は{UNRECORDED}）"
    runs = timeline["verification_runs"]
    failures = timeline["verification_failures"]
    if runs is None or failures is None:
        verify_text = f"統合時検証 {UNRECORDED}"
    else:
        failure_times = "・".join(_fmt_clock(stamp) for stamp in failures)
        verify_text = f"統合時検証 {runs}回・失敗 {len(failures)}回" + (f"（{failure_times}）" if failures else "")
    reviews = timeline["review_count"]
    review_text = f"実行レビュー {UNRECORDED}" if reviews is None else f"実行レビュー {reviews}回"
    ready = timeline["integration_ready_count"]
    ready_text = f"統合準備 {UNRECORDED}" if ready is None else f"統合準備 {ready}回"
    counts = f"{ready_text} / {permit_text} / {verify_text} / {review_text}"
    return [f"  段階: {' → '.join(steps)}", f"  {wait_text} / {counts}"]


def _throughput_lines(data: Snapshot) -> list[str]:
    win30 = data["windows"]["30m"]
    win3h = data["windows"]["3h"]
    goal = process_loop_status.target_text(win3h["adopted_non_merge"], data.get("backlog_non_merge_3h"))
    w3_nm = _fmt_count(win3h["adopted_non_merge"], "件")
    w3_all = _fmt_count(win3h["adopted_total"], "件")
    w3_add = _fmt_count(win3h["added"], "件")
    w3_rot = _fmt_count(win3h["rotations"], "回")
    w30_nm = _fmt_count(win30["adopted_non_merge"], "件")
    w30_all = _fmt_count(win30["adopted_total"], "件")
    w30_add = _fmt_count(win30["added"], "件")
    w30_rot = _fmt_count(win30["rotations"], "回")
    return [
        f"処理量(3時間): 非マージ採用 {w3_nm} / {goal}（全採用 {w3_all}、新規 {w3_add}、交代 {w3_rot}）",
        f"処理量(30分): 非マージ採用 {w30_nm}（全採用 {w30_all}、新規 {w30_add}、交代 {w30_rot}）",
    ]


def _capacity_lines(data: Snapshot) -> list[str]:
    lines = []
    queue = data["queue"]
    if queue is None:
        lines.append("キュー: 取得不能")
    else:
        merge = queue["merge"]
        merge_text = f"ready {merge['ready']}・hold {merge['hold']}・processing {merge['processing']}"
        lines.append(
            f"キュー: 選定候補 {queue['ready']}件（依存先と一緒に処理できるWIを含む） / マージ用({merge_text})"
            f" / hold {queue['hold']}件 / cooldown {queue['cooldown']}件 / 未回答UWI {queue['unanswered_uwi']}件"
        )
    res = data["resources"]
    vq = res["verification_queue"]
    cpu = res["cpu_load"]
    vq_text = (
        f"枠{vq['capacity']}・待機{vq['waiting']}件（最古 {_fmt_duration(vq['oldest_wait_seconds'])}）"
        if vq is not None
        else "不明"
    )
    cpu_text = f"load1 {cpu['load1']:.2f} / {cpu['cpus']}コア" if cpu is not None else "不明"
    lines.append(f"資源: 検証 {vq_text} / CPU {cpu_text}")
    return lines


def summary_lines(data: Snapshot) -> list[str]:
    """処理量・キュー・資源の行。レーンの工程ごとの所要は含めない。  pyfltr: allow-comment"""
    return [*_throughput_lines(data), *_capacity_lines(data)]


def format_text(data: Snapshot) -> str:
    sup = data["supervisor"]
    host = sup.get("host") or "?"
    status_label = f"このホスト（{host}）で{'稼働中' if sup['running'] else '停止'}"
    gen = sup["generation"] if sup["generation"] is not None else "?"
    wake_age = _fmt_age(sup["last_wake_age_seconds"])
    pending_text = f"{sup['pending_count']}件"
    if sup["pending_count"] and sup["oldest_pending_age_seconds"] is not None:
        pending_text += f"（最古 {_fmt_age(sup['oldest_pending_age_seconds'])}）"
    if held := sup.get("held_wakes"):
        pending_text += f"、受理・未配送の確証待ち {len(held)}配送"
    if sup.get("overdue_periodic") is None:
        pending_text += "、定期の期限超過 未確認（状態か実施の記録を読めない）"
    elif overdue := sup["overdue_periodic"]:
        oldest = max(item["overdue_seconds"] for item in overdue)
        delivered = sum(1 for item in overdue if item["delivered_unperformed"])
        pending_text += f"、定期の期限超過 {len(overdue)}件（最古 {_fmt_age(oldest)}、うち配送済み未実施 {delivered}件）"

    lines = [
        f"スーパーバイザー: {status_label}（第{gen}世代、最終起こし {wake_age}、未達積残 {pending_text}）",
        *_throughput_lines(data),
    ]
    for row in sup.get("held_wakes", []):
        lines.append(
            f"配送保留: 宛先 {row['session']} / 配送ID {row['delivery_id']} / 項目 "
            f"{', '.join(map(str, row['items'])) or '項目なし'}"
        )
    releases = data.get("next_release")
    if releases is None:
        lines.append("次のリリース: 取得できない")
    elif not releases:
        lines.append("次のリリース: 対象リポジトリなし")
    else:
        for repo, items in releases.items():
            lines.append(f"次のリリース（{repo}）: {len(items)}件")
            lines.extend(f"  {item['filename']} {item['title']}" for item in items)
    lines += _capacity_lines(data)

    lanes = data["lanes"]
    if lanes is None:
        lines.append("レーン: 取得不能")
    elif not lanes:
        lines.append("レーン: 0本")
    else:
        lines.append(f"レーン({len(lanes)}本):")
        for lane in lanes:
            wi_text = f"{lane['wi_count']}件" if lane["wi_count"] is not None else "?件"
            report_text = (
                f"{lane['latest_report_phase']}({_fmt_age(lane['latest_report_age_seconds'])})"
                if lane["latest_report_phase"]
                else "報告なし"
            )
            waiting_tag = "・統合待ち" if lane["integration_ready"] else ""
            retry_text = f"、統合準備{lane['integration_ready_count']}回" if lane["integration_ready_count"] else ""
            age_text = _fmt_duration(lane["age_seconds"])
            head = f"- {lane['lane']} [{lane['repo']}:{lane['base_branch']}]"
            lines.append(f"{head} WI {wi_text} / 経過 {age_text} / {report_text}{waiting_tag}{retry_text}")
            lines.extend(_timeline_lines(lane["timeline"]))
    recent = data["recent_integrated_lanes"]
    if recent is None:
        lines.append("直近3時間に統合したレーン: 取得不能")
    elif not recent:
        lines.append("直近3時間に統合したレーン: 0本")
    else:
        lines.append(f"直近3時間に統合したレーン({len(recent)}本):")
        for lane in recent:
            wi_text = f"{lane['wi_count']}件" if lane["wi_count"] is not None else "?件"
            timeline = lane["timeline"]
            started, finished = timeline["stages"][0]["at"], timeline["integrated_at"]
            total = None if started is None or finished is None else max(0, int(finished - started))
            place = "登録回収済み" if lane.get("registration") == "retired" else f"{lane['repo']}:{lane['base_branch']}"
            head = f"- {lane['lane']} [{place}]"
            lines.append(f"{head} WI {wi_text} / 統合 {_fmt_clock(finished)} / 起動から統合まで {_fmt_or_unrecorded(total)}")
            lines.extend(_timeline_lines(lane["timeline"]))
    return "\n".join(lines)


SNAPSHOT_GUIDE = "atk wi process-loop snapshotで確かめる"


def _efficiency_wi_line(directory: pathlib.Path, entries: list[entry_index.IndexedEntry]) -> str | None:
    linked = periodic.efficiency_wi(directory)
    if linked is None:
        return None
    matched = next((row for row in entries if row.path.name == linked), None)
    if matched is None or matched.state != "inbox":
        return None
    return f"  - 効率の点検でつないだWI: {linked}（inbox）。枠が空いたら通常のWIより先に着手する。"


def queue_lines(
    directory: pathlib.Path,
    queue: Mapping[str, Any],
    entries: list[entry_index.IndexedEntry],
    merge_line: str | None = None,
) -> list[str]:
    """再配分を判断する時に使う、未割当の件数と効率の点検でつないだWIの行。  pyfltr: allow-comment"""
    pending = [
        f"{kind}{row['count']}件（最古{row['oldest']}）"
        for kind, row in queue["unassigned"].items()
        if row["count"] and (merge_line is None or kind != "マージ用")
    ]
    lines = (
        [f"  - 未割当WI（ready・inbox）: {'、'.join(pending)}。全候補の配分と前回から残った理由を確かめる。"] if pending else []
    )
    if merge_line is not None:
        action = (
            "。全候補の配分と前回から残った理由を確かめる。"
            if not pending and queue["unassigned"].get("マージ用", {}).get("count")
            else ""
        )
        lines.append(f"  - {merge_line}{action}")
    efficiency = _efficiency_wi_line(directory, entries)
    return lines if efficiency is None else [*lines, efficiency]


def merge_wait_line(queue: QueueSummary | None, state: Mapping[str, Any] | None, now: float, *, observed: bool = False) -> str:
    entries = None if queue is None else queue.get("merge_wait_entries")
    previous = None if state is None else state.get("merge_wait")
    if observed and entries is not None:
        previous = merge_wait.advance(previous, {"at": now, "entries": entries})
    return merge_wait.line(merge_wait.summarize(entries, previous, now))


def recovery_lines(directory: pathlib.Path) -> list[str]:
    """有効な臨時回復の判断の行。判断を読めなければその旨の行。  pyfltr: allow-comment"""
    directives = judgment.directives(directory)
    if directives is None:
        return ["  - 臨時回復の判断は未取得。作業契約とWIで確かめる。"]
    return [f"  - {row['text']}。利用枠の実測と配分を見直す。" for row in directives if row["text"].startswith("臨時回復:")]


def regular_adoptions(notes: pathlib.Path, now: float, *, revision: str = "HEAD") -> int | None:
    adoptions = _adoptions(now, history(notes, now, revision=revision))
    return None if adoptions is None else adoptions["3h"]["adopted_regular"]


def shortfall_lines(
    directory: pathlib.Path,
    private_notes: pathlib.Path,
    *,
    now: float,
    queue: QueueSummary | None = None,
    counts: dict[str, int | None] | None = None,
) -> list[str]:
    """3時間の非マージ採用が目標に届かないときに、キューの再判定の伝言へ添える実績・目標と対象レーンの工程別所要。

    件数は`_adoptions`、判定は積み残しを見る`process_loop_status.verdict`、レーンは`_collect_lanes`、
    工程の行は`_timeline_lines`を使い、同じ入力の`snapshot`と同じ値を示す。
    `queue`は呼び出し元が同じ時刻に読んだ`scan_queue`の結果で、省くとここで読む。
    対象は直近に統合したレーン、なければ最長稼働中のレーンとする。
    目標を満たすときはレーンを集計せず空を返し、読めない値は対象なしと区別して未取得と示す。  pyfltr: allow-comment
    """
    target = process_loop_status.TARGET_REGULAR_3H
    actual = regular_adoptions(private_notes, now)
    if counts is not None:
        counts["処理量"] = actual
    if actual is None:
        return [f"  - 処理量: 3時間の非マージ採用を取得できず、目標{target}件と比べられない。{SNAPSHOT_GUIDE}。"]
    if queue is None:
        queue = scan_queue(private_notes, now, scan_entries(private_notes))
    waiting = None if queue is None else queue["backlog_regular"]
    result = process_loop_status.verdict(actual, waiting)
    if counts is not None:
        counts["未達"] = None if result is None else int(result == "未達")
    if result is None:
        return [
            f"  - 処理量: 3時間の非マージ採用 {actual}件 / 目標{target}件。積み残しを取得できず、"
            f"供給分を処理済みかを判定できない。{SNAPSHOT_GUIDE}。"
        ]
    if result != "未達":
        return []
    head = f"  - 処理量: 3時間の非マージ採用 {actual}件 / {process_loop_status.target_text(actual, waiting)}。"
    supervisor_id = (state_file.read(directory) or {}).get("supervisor_id")
    if not isinstance(supervisor_id, str) or not supervisor_id:
        return [f"{head}スーパーバイザーの状態を読めず、対象レーンと工程別の所要は未取得。{SNAPSHOT_GUIDE}。"]
    lanes, recent = _collect_lanes(supervisor_id, now, directory)
    if lanes is None or recent is None:
        return [f"{head}レーンの登録を読めず、工程別の所要は未取得。{SNAPSHOT_GUIDE}。"]
    if recent:
        lane, kind = recent[0], "直近に統合したレーン"
    elif lanes:
        lane, kind = lanes[0], "直近3時間の統合が無いため最長稼働中のレーン"
    else:
        return [f"{head}直近3時間に統合したレーンも稼働中のレーンも無い。"]
    return [f"{head}{kind}: {lane['lane']}", *(f"  {line}" for line in _timeline_lines(lane["timeline"]))]


def dumps_json(data: Snapshot) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)
