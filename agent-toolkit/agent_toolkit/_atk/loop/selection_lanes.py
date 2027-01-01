from __future__ import annotations

import dataclasses
import shlex
from collections.abc import Sequence
from typing import Any, assert_never

from agent_toolkit._atk.loop import assignment
from agent_toolkit._atk.wi import assignments, filters
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._common import private_notes
from agent_toolkit._common.wi_layout import entry_path
lazy from agent_toolkit._atk import lane_stage
lazy from agent_toolkit._atk.config_settings import ConfiguredRepository
lazy from agent_toolkit._atk.lane_stage import Stage
lazy from agent_toolkit._atk.loop import quota_deadline
lazy from agent_toolkit._atk.wi.listing_candidates import RepositorySnapshot


@dataclasses.dataclass(frozen=True)
class OwnLane:
    record: dict[str, Any] = dataclasses.field(repr=False)
    wis: tuple[str, ...] = ()

    @property
    def title(self) -> str:
        return str(self.record.get("display_lane") or self.record["lane"])

    @property
    def choice(self) -> str:
        product = f"{self.record['subscription_only']}、" if self.subscription_only else ""
        return f"{self.title}（{product}`--lane {self.record['lane']}`）"

    @property
    def subscription_only(self) -> bool:
        return assignments.is_surplus(self.record)


def own_lanes(
    repository: ConfiguredRepository, supervisor_id: str | None, deadlines: Sequence[quota_deadline.Deadline]
) -> dict[assignment.Lane, OwnLane]:
    from agent_toolkit._atk import lane_create, lane_records  # noqa: PLC0415

    found: dict[assignment.Lane, OwnLane] = {}
    if supervisor_id is None:
        return found
    for path, record in lane_create.slot_records(repository):
        try:
            if record.get("ready") is not True:
                continue
            owner, wis = lane_records.lane_wi_ownership(record, frozenset({supervisor_id}))
            own = owner == "owned" or (owner == "unleased" and supervisor_id in record.get(lane_records.ASSIGNED_BY, ()))
            state = lane_records.allocation(dict(record))
            submitting = assignments.submitting_since(path)
            deadline = quota_deadline.lane_worker(record, wis).deadline(deadlines) if deadlines else None
            expiring = None if deadline is None else deadline.text
            lane = assignment.Lane(str(path), frozenset(wis) & set(state["remaining_wis"]), submitting, expiring)
            if not own or _delivered(record) or lane.room <= 0 or _only_merges(lane.remaining):
                continue
            if submitting is None:
                lane_create.require_addable(record, lane_records.caller_sessions() | {supervisor_id})
        except OSError, ValueError, KeyError:
            continue
        found[lane] = OwnLane(record, tuple(wis))
    return found


def _delivered(record: dict[str, Any]) -> bool:
    match lane_stage.stage(record):
        case Stage.INTEGRATED | Stage.SUBMITTED:
            return True
        case Stage.WORKING | Stage.SUBMITTING | Stage.RETURNED | Stage.INTEGRATING | Stage.SUSPENDED:
            return False
        case unhandled:
            assert_never(unhandled)


def _only_merges(names: frozenset[str]) -> bool:
    notes = private_notes.default_private_notes()

    def merges(name: str) -> bool:
        try:
            parsed = parse_frontmatter(entry_path(notes, name).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return False
        return parsed is not None and filters.merge_branch("awi", parsed[0]) is not None

    return bool(names) and all(map(merges, names))


def full(snapshot: RepositorySnapshot) -> bool:
    from agent_toolkit._atk import lane_create  # noqa: PLC0415

    ordinary = [path for path, record in lane_create.slot_records(snapshot.repository) if not assignments.is_surplus(record)]
    return len(ordinary) >= snapshot.lane_limit


def command(repository: ConfiguredRepository, names: tuple[str, ...], lane: OwnLane | None) -> str:
    if lane is not None:
        target = ["--repo", str(lane.record["repo"]), "--base-branch", str(lane.record["base_branch"])]
        names = (*lane.wis, *(name for name in names if name not in lane.wis))
    elif repository.branch is not None:
        target = ["--repo", str(repository.worktree), "--base-branch", repository.branch]
    else:
        target = ["--integration-worktree", str(repository.worktree)]
    key = str(lane.record["lane"]) if lane is not None else f"lane-{names[0].removesuffix('.md')}"
    wis = [value for name in names for value in ("--wi", name)]
    return shlex.join(["atk", "lane", "create", *target, "--lane", key, *wis])
