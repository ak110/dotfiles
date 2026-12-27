from __future__ import annotations

import collections
import dataclasses
import pathlib
import re
import time
from typing import Any, assert_never

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import snapshot
from agent_toolkit._atk.wi import assignments, frontmatter, lease_owner, listing_candidates
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING
from agent_toolkit._common import private_notes, session_registry
lazy from agent_toolkit._atk import lane_stage
lazy from agent_toolkit._atk.lane_stage import Stage
lazy from agent_toolkit._atk.wi.listing_candidates import RepositorySnapshot

RUNNING = "担当が動作中"
STOPPED = "担当停止"
RECOVERY = "回収待ち"
UNKNOWN = "照合できない"
STATES = (RUNNING, STOPPED, RECOVERY)


def state(row: dict[str, Any]) -> str:
    if row.get("delete_action") == "removable":
        return RECOVERY
    working = row.get("worker_running")
    if working is None:
        return UNKNOWN
    return RUNNING if working else STOPPED


def classify(rows: list[dict[str, Any]], ready: set[str]) -> tuple[list[str], list[str]]:
    running, idle = [], []
    for row in rows:
        if row.get("recovered") or "worker_running" not in row:
            continue
        name = row.get("display_lane") or row["lane"]
        found = state(row)
        if found == RUNNING:
            running.append(name)
        elif (
            found == STOPPED
            and row.get("stage") != Stage.SUBMITTED
            and (remaining := sorted(ready.intersection(row["remaining_wis"])))
        ):
            idle.append(f"{name}（{row['lane']}）は担当停止。再開を判断する: {', '.join(remaining)}")
    return running, idle


@dataclasses.dataclass(frozen=True)
class Usage:
    states: tuple[str, ...]
    limit: int
    surplus: Usage | None = None

    @property
    def full(self) -> bool:
        return len(self.states) >= self.limit

    def counts(self) -> dict[str, int]:
        found = collections.Counter(self.states)
        return {name: found[name] for name in (*STATES, UNKNOWN) if name != UNKNOWN or found[name]}

    def text(self) -> str:
        detail = "・".join(f"{name}{count}" for name, count in self.counts().items())
        shown = f"使用中{len(self.states)}/上限{self.limit}（{detail}）"
        return shown if self.surplus is None else f"{shown}、余り枠のレーン {self.surplus.text()}"

    def as_json(self) -> dict[str, Any]:
        shown: dict[str, Any] = {"used": len(self.states), "limit": self.limit, "states": self.counts(), "text": self.text()}
        return shown if self.surplus is None else {**shown, "surplus": self.surplus.as_json()}


def usage(scope: RepositorySnapshot, rows: list[dict[str, Any]]) -> Usage:
    # lane_createはWIのCLIを通じてこのモジュールの呼び出し元へ戻るため、使う時に読み込む。
    # pyfltr: allow-comment(判断の理由)
    from agent_toolkit._atk import lane_create  # noqa: PLC0415

    by_path = {str(row.get("record_path")): row for row in rows}
    ordinary: list[str] = []
    surplus: list[str] = []
    for path, record in lane_create.slot_records(scope.repository):
        match lane_stage.stage(record):
            case Stage.INTEGRATED | Stage.REMOVED | Stage.SUBMITTED:
                found = RECOVERY
            case Stage.WORKING | Stage.SUBMITTING | Stage.RETURNED | Stage.INTEGRATING | Stage.SUSPENDED:
                found = state(by_path.get(str(path), {}))
            case unhandled:
                assert_never(unhandled)
        (surplus if assignments.is_surplus(record) else ordinary).append(found)
    return Usage(tuple(ordinary), scope.lane_limit, Usage(tuple(surplus), scope.surplus_lane_limit()) if surplus else None)


def collect(notes: pathlib.Path | None = None) -> tuple[list[str], list[str]]:
    notes = notes or private_notes.default_private_notes()
    rows, unknown = resources()
    if not rows:
        return classify(rows, set()) if not unknown else ([], unreadable(rows))
    entries = snapshot.scan_entries(notes)
    ready: set[str] = set()
    queue = snapshot.scan_queue(notes, time.time(), entries, actionable=ready)
    return from_queue(entries, ready, unknown=unknown or queue is None, rows=rows)


def resources() -> tuple[list[dict[str, Any]], bool]:
    from agent_toolkit._atk import lane_cleanup  # noqa: PLC0415

    try:
        return lane_cleanup.summarize_resources(frozenset())
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        return [], True


def from_queue(
    entries: list[Any] | None, ready: set[str], *, unknown: bool = False, rows: list[dict[str, Any]] | None = None
) -> tuple[list[str], list[str]]:
    if rows is None:
        rows, incomplete = resources()
        unknown |= incomplete
    ready = ready.difference(entry.path.name for entry in entries or [] if frontmatter.is_observation(entry.metadata))
    running, idle = classify(rows, ready)
    if unknown:
        idle += unreadable(rows)
    return running, idle


def unreadable(rows: list[dict[str, Any]]) -> list[str]:
    return [
        f"レーン{row.get('display_lane') or row['lane']}を照合できない: {row['reason']}"
        f"（登録: {row['record_path']}）。{row['next_action']}"
        for row in rows
        if row.get("delete_action") == "indeterminate"
    ] or ["レーンの登録かWIキューを読めない。`atk lane list`と`atk wi list`で読めないファイルを確かめる"]


def _has_worker(entry: Any, rows: list[dict[str, Any]], *, in_lane: bool) -> bool:
    if entry.state != WI_STATE_PROCESSING:
        return False
    holder = lease_owner.holder_of(entry.metadata)
    if holder is not None:
        if not holder.place.same(place.current()):
            return True
        if isinstance(holder, lease_owner.Owner) and holder.kind in {lease_owner.Kind.CONVERSATION, lease_owner.Kind.USER}:
            return True
        if (
            isinstance(holder, lease_owner.Owner)
            and holder.kind is lease_owner.Kind.DELEGATE
            and holder.session is not None
            and session_registry.resolve_conversation(holder.session).phase in session_registry.ACTIVE_PHASES
        ):
            return True
    return in_lane_worker(entry.path.name, rows, in_lane=in_lane)


def in_lane_worker(name: str, rows: list[dict[str, Any]], *, in_lane: bool) -> bool:
    lanes = [row for row in rows if name in row.get("remaining_wis", [])]
    return in_lane if not lanes else any(state(row) != STOPPED for row in lanes)


def unattended(entries: list[Any], divisions: dict[str, str], rows: list[dict[str, Any]]) -> list[str]:
    return sorted(
        entry.path.name
        for entry in entries
        if (division := divisions.get(entry.path.name)) is not None
        and not _has_worker(entry, rows, in_lane=division == listing_candidates.IN_LANE)
    )


def report(text: str, running: list[str], idle: list[str]) -> str:
    heading = re.search(r"(?m)^##[ \t]+進行中の変更[ \t]*$", text)
    if not heading or not (running or idle):
        return text
    checked = "稼働を確認したレーン: " + ("、".join(running) or "なし")
    return "\n".join([text[: heading.end()], checked, *idle, text[heading.end() :]])
