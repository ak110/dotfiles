from __future__ import annotations

import datetime
import json
import pathlib
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from agent_toolkit._atk import config_usage_view, place, status_resources
from agent_toolkit._atk.loop import (
    claude_guard,
    lead_time,
    neglect,
    periodic,
    queue_progress,
    release_items,
    runner,
    selection,
    supervisor_records,
    throughput,
)
from agent_toolkit._atk.loop.snapshot_format import _timeline_lines as _timeline_lines
from agent_toolkit._atk.loop.snapshot_format import format_text as format_text
from agent_toolkit._atk.loop.snapshot_format import summary_lines as summary_lines
from agent_toolkit._atk.loop.snapshot_lanes import LaneRow as LaneRow
from agent_toolkit._atk.loop.snapshot_lanes import _active_wis as _active_wis
from agent_toolkit._atk.loop.snapshot_lanes import _age_seconds as _age_seconds
from agent_toolkit._atk.loop.snapshot_lanes import _collect_lanes as _collect_lanes
from agent_toolkit._atk.loop.snapshot_lanes import _lane_row as _lane_row
from agent_toolkit._atk.loop_state import drain, publication_scope, state_file
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import entry_index, lease, lease_owner, listing_candidates
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import uwi_scan as wi_uwi_scan
from agent_toolkit._common import private_notes as wi_private_notes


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
    drain: dict[str, Any] | None


class Window(TypedDict):
    adopted_total: int | None
    adopted_regular: int | None
    adopted_kinds: dict[str, int] | None
    added: int | None
    rotations: int | None


class Unassigned(TypedDict):
    count: int
    oldest: str | None


class RepositoryRow(TypedDict):
    target: str
    name: str
    divisions: dict[str, int]
    lanes: dict[str, Any] | None
    summary: str
    line: str


class QueueSummary(TypedDict):
    repositories: list[RepositoryRow] | None
    unassigned: dict[str, Unassigned] | None
    merge_elsewhere: Unassigned
    """公開担当の場所かマージキュー担当が取り込むため、未割当と滞留に含めない。 pyfltr: allow-comment(判断の理由)"""
    merge: dict[str, int]
    hold: int
    cooldown: int
    unanswered_uwi: int
    high: dict[str, str]
    undecided: list[str]
    neglect_candidates: dict[str, str]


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


class Summary(TypedDict):
    neglect: neglect.View | None
    windows: dict[str, Window]
    queue: QueueSummary | None
    resources: Resources


class Snapshot(Summary):
    at: float
    supervisor: SupervisorSummary
    lead_times: dict[str, lead_time.LeadTime] | None
    next_release: dict[str, list[release_items.ReleaseItem]] | None
    lanes: list[LaneRow] | None
    recent_integrated_lanes: list[LaneRow] | None


def history(notes: pathlib.Path, now: float, *, revision: str = "HEAD") -> throughput.History | None:
    if not (notes / ".git").exists():
        return None
    return throughput.read_history(notes, now, revision=revision)  # noqa: SLF001


def _adoptions(now: float, history: throughput.History | None) -> dict[str, throughput.ThroughputWindow] | None:
    if history is None:
        return None
    counts = throughput.measure(history, now)  # noqa: SLF001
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


def scan_entries(notes: pathlib.Path, *, cache_path: pathlib.Path | None = None) -> list[entry_index.IndexedEntry] | None:
    if not notes.is_dir():
        return None
    try:
        index = entry_index.EntryIndex(
            notes,
            cache_path=cache_path or entry_index.default_cache_path(),
            verify_content=True,
            save=cache_path is not None,
        )
        entries, warnings = index.scan(wi_constants.WI_STATES)
    except OSError, ValueError:
        return None
    return None if warnings else entries


def _may_be_neglected(row: entry_index.IndexedEntry, *, published_here: bool) -> bool:
    if (
        row.kind != wi_constants.WI_TYPE_AWI
        or wi_filters.merge_branch(row.kind, row.metadata) is not None
        or wi_constants.priority_of(row.metadata, row.kind) == "low"
    ):
        return False
    if row.state == wi_constants.WI_STATE_PROCESSING and lease_owner.holder_of(row.metadata) is not None:
        return lease_owner.held_by_process_loop(row.metadata)
    return published_here


def undecided_names(entries: list[entry_index.IndexedEntry], supervisor_id: str | None) -> list[str]:
    def waits(row: entry_index.IndexedEntry) -> bool:
        if row.state != wi_constants.WI_STATE_PROCESSING:
            return row.state == wi_constants.WI_STATE_INBOX
        holder = lease_owner.holder_of(row.metadata)
        return holder is None or listing_candidates.held_by_supervisor(holder, supervisor_id, place.current())

    return [row.path.name for row in entries if row.metadata.get("target_repo") == wi_constants.UNDECIDED_REPO and waits(row)]


def observe_queue(
    notes: pathlib.Path, now: float, entries: list[entry_index.IndexedEntry] | None
) -> queue_progress.Queue | None:
    if entries is None:
        return None
    try:
        return queue_progress.observe(
            notes, entries, wi_branches.registry(), now=datetime.datetime.fromtimestamp(now, tz=datetime.UTC)
        )
    except OSError, ValueError:
        return None


def scan_queue(
    notes: pathlib.Path,
    now: float,
    entries: list[entry_index.IndexedEntry] | None,
    *,
    actionable: set[str] | None = None,
    lane_rows: list[dict[str, Any]] | None = None,
    observed: queue_progress.Queue | None = None,
) -> QueueSummary | None:
    from agent_toolkit._atk.loop import lane_presence  # noqa: PLC0415

    observed = observed or observe_queue(notes, now, entries)
    if entries is None or observed is None:
        return None
    assert observed.here is not None
    readiness, here = observed.result, observed.here
    ready_set = listing_candidates.selection_names(observed.snapshot, readiness)
    if actionable is not None:
        actionable.update(ready_set.intersection(readiness.ready))
    merge_counts: Counter[str] = Counter()
    repositories: list[RepositoryRow] = []
    division_of = observed.divisions
    published_here: set[str] = set()
    for scope, divisions in observed.scopes:
        if listing_candidates.responsible_here(scope.repository.repo_id):
            published_here.update(divisions.of)
        usage = None if lane_rows is None else lane_presence.usage(scope, lane_rows)
        summary = selection.repository_summary(divisions, "未取得" if usage is None else usage.text())
        repositories.append(
            {
                "target": scope.repository.key,
                "name": selection.target_name(scope),
                "divisions": divisions.counts(),
                "lanes": None if usage is None else usage.as_json(),
                "summary": summary,
                "line": f"{selection.target_name(scope)}: {summary}",
            }
        )
    candidates: dict[str, list[str]] = {"通常": [], "マージ用": [], "公開後の確認": [], "回答済みUWI": []}
    elsewhere: list[str] = []
    hold_count = 0
    unanswered_uwi = 0
    high: dict[str, str] = {}
    neglect_candidates: dict[str, str] = {}
    startable = {*readiness.ready, *readiness.startable_together}
    for row in entries:
        if row.state not in wi_constants.WI_ACTIVE_STATES:
            continue
        is_ready = row.path.name in ready_set
        division = division_of.get(row.path.name)
        if division == listing_candidates.PUBLISHER_WAIT:
            elsewhere.append(row.path.name)
        elif (
            division is not None
            and row.path.name in readiness.ready
            and wi_constants.priority_of(row.metadata, row.kind) == "high"
        ):
            high[row.path.name] = division
        if (
            division is not None
            and row.path.name in startable
            and _may_be_neglected(row, published_here=row.path.name in published_here)
        ):
            neglect_candidates[row.path.name] = division
        if row.kind == wi_constants.WI_TYPE_AWI:
            if row.state == "hold":
                hold_count += 1
            if division == listing_candidates.UNASSIGNED:
                branch = wi_filters.merge_branch(row.kind, row.metadata)
                if wi_frontmatter.is_observation(row.metadata):
                    candidates["公開後の確認"].append(row.path.name)
                elif branch is None:
                    candidates["通常"].append(row.path.name)
                else:
                    candidates["マージ用"].append(row.path.name)
            if row.metadata.get("merge_branch"):
                if row.state == "inbox" and is_ready:
                    merge_counts["ready"] += 1
                elif row.state in {"hold", "processing"}:
                    merge_counts[row.state] += 1
        elif row.kind == wi_constants.WI_TYPE_UWI and division == listing_candidates.UNASSIGNED:
            candidates["回答済みUWI"].append(row.path.name)
        elif (
            row.kind == wi_constants.WI_TYPE_UWI
            and not wi_uwi_scan.is_report(row.text)
            and not wi_uwi_scan.is_uwi_answered(row.text)
        ):
            unanswered_uwi += 1
    return {
        "repositories": repositories,
        "unassigned": None
        if not here.lanes_readable
        else {kind: {"count": len(names), "oldest": min(names, default=None)} for kind, names in candidates.items()},
        "merge_elsewhere": {"count": len(elsewhere), "oldest": min(elsewhere, default=None)},
        "merge": {key: merge_counts[key] for key in ("ready", "hold", "processing")},
        "hold": hold_count,
        "cooldown": len(readiness.cooldown_pending),
        "unanswered_uwi": unanswered_uwi,
        "high": high,
        "undecided": undecided_names(entries, here.supervisor_id),
        "neglect_candidates": neglect_candidates,
    }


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


def _overdue_periodic(
    done: Mapping[str, float], state: Mapping[str, Any], now: float, *, draining: bool = False
) -> list[OverdueJob]:
    origin = state.get("periodic_origin")
    sent = _float_map(state.get("periodic_sent"))
    due = periodic.due_jobs(
        done,
        sent,
        float(origin) if isinstance(origin, (int, float)) and not isinstance(origin, bool) else None,
        _periodic_flights(state),
        now,
        pressed=lambda: claude_guard.claude_quota_pressed(now),
        publishing=publication_scope.publishing_place,
        draining=draining,
    )
    runs, pending = state.get("periodic_runs"), state.get("pending")
    advancing = {*(runs if isinstance(runs, Mapping) else ())} | {
        item.get("periodic") for item in (pending if isinstance(pending, list) else ()) if isinstance(item, Mapping)
    }
    return [
        {
            "job": item.job.key,
            "overdue_seconds": max(0, int(now - item.standalone_at)),
            "delivered_unperformed": item.job.key in sent and (item.last is None or sent[item.job.key] > item.last),
        }
        for item in due
        if item.standalone_at is not None and item.job.key not in advancing
    ]


def _periodic_in_flight(done: Mapping[str, float], state: Mapping[str, Any]) -> list[str]:
    return sorted({key for flight in _periodic_flights(state) for key, value in flight.items() if value == done.get(key)})


def _supervisor_summary(directory: pathlib.Path, state: Mapping[str, Any] | None, now: float) -> SupervisorSummary:
    pending = (state or {}).get("pending")
    attempts = (state or {}).get("wake_attempts")
    held: list[HeldWake] = [
        {"delivery_id": ident, "session": entry.get("session"), "items": entry["items"], "reason": "担当へ渡るのを待っている"}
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
    waiting_end = drain.view(directory, state)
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
        "overdue_periodic": None
        if state is None or done is None
        else _overdue_periodic(done, state, now, draining=waiting_end is not None),
        "periodic_in_flight": None if state is None or done is None else _periodic_in_flight(done, state),
        "drain": waiting_end,
    }


def _summarize(
    directory: pathlib.Path,
    notes: pathlib.Path,
    state: Mapping[str, Any] | None,
    entries: list[entry_index.IndexedEntry] | None,
    now: float,
) -> Summary:
    from agent_toolkit._atk.loop import lane_presence  # noqa: PLC0415

    lane_rows = lane_presence.resources()[0]
    queue = scan_queue(notes, now, entries, lane_rows=lane_rows)
    changes = history(notes, now)
    rotations = _rotation_times(state)
    added_times = None if changes is None else [float(stamp) for stamp in changes[0].values()]
    adoptions = _adoptions(now, changes)

    windows: dict[str, Window] = {
        label: {
            "adopted_total": None if adoptions is None else adoptions[label]["adopted"],
            "adopted_regular": None if adoptions is None else adoptions[label]["adopted_regular"],
            "adopted_kinds": None if adoptions is None else adoptions[label]["kinds"],
            "added": _count_window(added_times, now, duration),
            "rotations": _count_window(rotations, now, duration),
        }
        for label, duration in (("30m", throughput.INTERVAL), ("3h", throughput.WINDOW))
    }

    pressure = status_resources.queue_pressure(now)
    load = status_resources.load_pressure()
    return {
        "neglect": neglect.as_json(neglect_summary(state, observe_neglect(directory, entries, queue, lane_rows, now))),
        "windows": windows,
        "queue": queue,
        "resources": {
            "verification_queue": (
                None
                if pressure is None
                else {"capacity": pressure[0], "waiting": pressure[1], "oldest_wait_seconds": int(pressure[2])}
            ),
            "cpu_load": None if load is None else {"load1": load[0], "cpus": load[1]},
        },
    }


def summary(directory: pathlib.Path, notes: pathlib.Path, *, now: float, cache_path: pathlib.Path) -> list[str]:
    state = state_file.read(directory)
    data = _summarize(directory, notes, state, scan_entries(notes, cache_path=cache_path), now)
    return summary_lines(data, drain.view(directory, state))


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
    base = _summarize(resolved_dir, resolved_notes, state, entries, resolved_now)
    lanes, recent_integrated = _collect_lanes(supervisor["supervisor_id"], resolved_now, resolved_dir, entries or ())
    return {
        "at": resolved_now,
        "neglect": base["neglect"],
        "supervisor": supervisor,
        "windows": base["windows"],
        "lead_times": None if entries is None else lead_time.measure(entries, resolved_now),
        "queue": base["queue"],
        "next_release": None if entries is None else release_items.collect(entries),
        "lanes": lanes,
        "recent_integrated_lanes": recent_integrated,
        "resources": base["resources"],
    }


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
) -> list[str]:
    pending = [f"{kind}{row['count']}件（最古{row['oldest']}）" for kind, row in queue["unassigned"].items() if row["count"]]
    lines = (
        [f"  - 未割当WI（ready・inbox）: {'、'.join(pending)}。全候補の配分と前回から残った理由を確かめる。"] if pending else []
    )
    if elsewhere := queue.get("merge_elsewhere", {}).get("count"):
        lines.append(
            f"  - 公開担当の取り込み待ち: マージ用{elsewhere}件。"
            "公開担当の場所かマージキュー担当が取り込むため、ここでは割り当てない。"
        )
    efficiency = _efficiency_wi_line(directory, entries)
    return lines if efficiency is None else [*lines, efficiency]


def regular_adoptions(notes: pathlib.Path, now: float, *, revision: str = "HEAD") -> throughput.ThroughputWindow | None:
    adoptions = _adoptions(now, history(notes, now, revision=revision))
    return None if adoptions is None else adoptions["3h"]


def observe_neglect(
    directory: pathlib.Path,
    entries: list[entry_index.IndexedEntry] | None,
    queue: QueueSummary | None,
    lane_rows: list[dict[str, Any]],
    now: float,
) -> neglect.Observation | None:
    from agent_toolkit._atk.loop import lane_presence  # noqa: PLC0415

    if entries is None or queue is None or queue["unassigned"] is None or drain.read(directory) is not None:
        return None
    return {
        "at": now,
        "startable": config_usage_view.startable("execute"),
        "names": lane_presence.unattended(entries, queue["neglect_candidates"], lane_rows),
    }


def neglect_summary(state: Mapping[str, Any] | None, observation: neglect.Observation | None) -> neglect.Summary | None:
    if observation is None:
        return None
    return neglect.summarize(neglect.advance(None if state is None else state.get("neglect"), observation))


def dumps_json(data: Snapshot) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)
