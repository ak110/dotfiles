from __future__ import annotations

import pathlib
import subprocess
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from agent_toolkit._atk import lane_records, lane_run, place
from agent_toolkit._atk.loop import children, merge_queue_worker, periodic_commands, scheduled_release, snapshot
from agent_toolkit._atk.loop.supervisor_records import ACTIVE_STATUSES, Remains
from agent_toolkit._atk.loop_state import drain, state_file
from agent_toolkit._atk.wi import lease_owner
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING
from agent_toolkit._common import agents_db
from agent_toolkit._common.diagnostic_redaction import redact_secrets

_LIST_SECONDS = 60
_INTEGRATING = frozenset({"prepared", "merging", "verified", "git-integrated"})


def _left(title: str, row: Mapping[str, Any], parent: str | None) -> str:
    named = f"{title}: {row.get('label') or '名前なし'}（{row['session_id']}）"
    if parent is None:
        return named
    return (
        f"{named}。起動した担当が終了しているので、"
        f"`atk agents transfer-ownership --predecessor-session-id {parent} --session-id {row['session_id']}`で引き取る"
    )


def owned(holder: lease_owner.Holder | None, residents: frozenset[str]) -> bool:
    if holder is None or not holder.place.same(place.current()):
        return False
    sessions = [holder.session] if holder.session else []
    if isinstance(holder, lease_owner.Lease):
        return (holder.process_loop or holder.delegated) and lease_owner.launched_from(sessions, residents)
    if holder.kind is lease_owner.Kind.PROCESS_LOOP:
        return holder.session in residents
    return holder.kind is lease_owner.Kind.DELEGATE and lease_owner.launched_from(sessions, residents)


def processing(notes: pathlib.Path, residents: frozenset[str]) -> dict[str, lease_owner.Holder]:
    entries = snapshot.scan_entries(notes)
    if entries is None:
        raise ValueError("WIのキューを読めない")
    holders = {
        entry.path.name: lease_owner.holder_of(entry.metadata) for entry in entries if entry.state == WI_STATE_PROCESSING
    }
    return {name: holder for name, holder in holders.items() if holder is not None and owned(holder, residents)}


def _lanes(notes: pathlib.Path, residents: frozenset[str]) -> Iterable[tuple[pathlib.Path, dict]]:
    listed = lane_records.list_resources()
    if listed["errors"]:
        raise ValueError(listed["errors"][0]["reason"])
    for row in listed["records"]:
        record = row["record"]
        if lane_records.recovered(record):
            continue
        holders = lease_owner.current_leases(notes, lane_records.allocation(dict(record))["lane_wis"])
        if not holders or any(owned(holder, residents) for holder in holders.values()):
            yield pathlib.Path(row["record_path"]), record


def started_wis(notes: pathlib.Path, residents: frozenset[str]) -> set[str]:
    held = processing(notes, residents)
    found = {
        name
        for name, holder in held.items()
        if isinstance(holder, lease_owner.Owner) and holder.kind is lease_owner.Kind.DELEGATE
    }
    for path, record in _lanes(notes, residents):
        if lane_run.is_running(path, record):
            found |= held.keys() & set(lane_records.allocation(dict(record))["lane_wis"])
    return found


def collect(directory: pathlib.Path, notes: pathlib.Path, supervisor_id: str, residents: frozenset[str]) -> Remains:
    workers: list[int] = []
    working: list[str] = []
    judgments: list[str] = []

    def part(title: str, read: Callable[[], None]) -> None:
        try:
            read()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            working.append(f"{title}を照会できない（{' '.join(redact_secrets(str(error)).split())[:200]}）")

    def agents() -> None:
        result = children.atk(["agents", "list", "--json"], session_id=supervisor_id, timeout=_LIST_SECONDS)
        if result.returncode != 0:
            raise ValueError(children.tail(result, 200))
        failures = agents_db.orphaned_failures(supervisor_id)
        listed = residents | {row["session_id"] for row in failures}
        rows = [row for row in children.json_output(result)["sessions"] if row["session_id"] not in listed]
        active = [row for row in rows if row.get("status") in ACTIVE_STATUSES]
        workers.append(len(active))
        if active:
            working.append("動いている担当: " + "、".join(str(row.get("label") or row["session_id"]) for row in active))
        ended = agents_db.parents_ended()
        judgments.extend(
            _left("未回収の結果", row, ended.get(row["session_id"]))
            for row in rows
            if row not in active and row.get("result_available")
        )
        judgments.extend(_left("失敗した起動", row, row["host_session_id"]) for row in failures)

    def lanes() -> None:
        for path, record in _lanes(notes, residents):
            name = lane_records.display_lane(record)
            if lane_run.is_running(path, record):
                working.append(f"動いているlane-run: {name}")
            if (record.get("integration") or {}).get("phase") in _INTEGRATING:
                judgments.append(f"取り込みの途中のレーン: {name}")

    def releases() -> None:
        working.extend(f"進行中の定時便: {slot}" for slot in scheduled_release.active(directory))
        working.extend(f"進行中のマージキュー: {name}" for name in merge_queue_worker.active(directory))

    def wis() -> None:
        judgments.extend(f"処理中のWI: {name}" for name in sorted(processing(notes, residents)))

    def unpushed() -> None:
        ahead, unknown = periodic_commands.unpublished_refs()
        judgments.extend(f"未pushの変更: {name}" for name, _count in ahead)
        working.extend(f"未pushの変更を照会できない: {name}" for name, configured in unknown.items() if configured)

    part("担当", agents)
    part("レーン", lanes)
    part("定時便", releases)
    part("処理中のWI", wis)
    part("未pushの変更", unpushed)
    return Remains(workers[0] if workers else None, tuple(working), tuple(judgments))


def read_started(directory: pathlib.Path, notes: pathlib.Path) -> set[str]:
    return started_wis(notes, drain.resident_sessions(state_file.read(directory)))
