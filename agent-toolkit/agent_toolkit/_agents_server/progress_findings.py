from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable
    from typing import Any

    from agent_toolkit._agents_server import progress_evidence
    from agent_toolkit._atk.loop.lane_presence import Usage
    from agent_toolkit._atk.wi.listing import RepositorySnapshot
    from agent_toolkit._atk.wi.listing_candidates import Divisions

SELF_CHECK_INTERVAL_SECONDS = 30 * 60
OVERRUN_RATIO = 2
"""正常に進む作業の約半分は中央値を超える。2026年12月の7日間の知らせでは、超えた分の6割が中央値の2倍未満だった。
pyfltr: allow-comment(判断の理由)
"""


def time_overruns(
    scope: RepositorySnapshot,
    processing: dict[str, float] | None,
    now: float,
    *,
    completed: frozenset[str] = frozenset(),
) -> tuple[tuple[Overrun, ...], tuple[str, ...]] | None:
    from functools import partial
    from statistics import median

    from agent_toolkit._agents_server.progress_history import (
        checked,
        evidence_field,
        read_timestamp,
    )
    from agent_toolkit._atk.wi import constants, headings
    from agent_toolkit._atk.wi.entry_text import parse_frontmatter

    if processing is None:
        return None
    durations: list[float] = []
    for path, _, body, state, kind in scope.entries:
        if state == constants.WI_STATE_ADOPTED and kind == constants.WI_TYPE_AWI and path.name in processing:
            adopted_at = (parse_frontmatter(body) or ({}, ""))[0].get("adopted_at")
            if adopted_at is None:
                adopted_at = evidence_field(headings.last_h2_section_lines(body, "処理結果") or (), "処理日時")
            ended = checked(partial(read_timestamp, adopted_at, now), None)
            if ended is not None and ended > processing[path.name]:
                durations.append(ended - processing[path.name])
    if len(durations) < 3:
        return None
    estimate = (median(durations), len(durations))
    overdue = []
    missing = []
    for path, _, _, state, kind in scope.entries:
        name = path.name
        if (
            kind != constants.WI_TYPE_AWI
            or state != constants.WI_STATE_PROCESSING
            or name in completed
            or name in scope.readiness.blocked_reasons
        ):
            continue
        stamp = processing.get(name)
        if stamp is None:
            missing.append(name)
        elif now - stamp > estimate[0] * OVERRUN_RATIO:
            overdue.append((name, now - stamp, *estimate))
    return tuple(sorted(overdue)), tuple(sorted(missing))


type Overrun = tuple[str, float, float, int]


@dataclasses.dataclass(frozen=True)
class ScopeEvidence:
    ready: set[str]
    unassigned: set[str]
    live_lanes: set[str]
    unattended: tuple[str, ...]
    overruns: tuple[tuple[Overrun, ...], tuple[str, ...]] | None
    ordinary_lane_wis: tuple[frozenset[str], ...] = ()
    divisions: Divisions | None = None
    usage: Usage | None = None


def elsewhere(scope: RepositorySnapshot) -> frozenset[str]:
    from agent_toolkit._atk.wi import constants, frontmatter, lease

    here = None
    found = set()
    for path, _, text, state, _kind in scope.entries:
        if state != constants.WI_STATE_PROCESSING:
            continue
        here = here or lease.observer().place
        if lease.held_elsewhere((frontmatter.parse_frontmatter(text) or ({}, ""))[0], here=here):
            found.add(path.name)
    return frozenset(found)


def _unattended(names: set[str], divisions: Divisions, usage: Usage, lane_rows: list[dict[str, Any]]) -> tuple[str, ...]:
    """会話の委譲の記録には、担当ごとのプロセスで動くprocess-loopの担当が残らないため、レーンの登録と担当の生死
    で決める。 pyfltr: allow-comment(判断の理由)
    """
    from agent_toolkit._atk.loop import lane_presence
    from agent_toolkit._atk.wi import listing_candidates

    if lane_presence.RUNNING in usage.states:
        return ()
    assignable = (listing_candidates.UNASSIGNED, listing_candidates.RESUME, listing_candidates.IN_LANE)
    return tuple(
        sorted(
            name
            for name in names
            if (division := divisions.of.get(name)) in assignable
            and not lane_presence.in_lane_worker(name, lane_rows, in_lane=division == listing_candidates.IN_LANE)
        )
    )


def inspect_scope(
    scope: RepositorySnapshot,
    assigned: progress_evidence.Assignments,
    now: float,
    processing_times: Callable[[pathlib.Path, float, str], dict[str, float] | None],
    lane_rows: list[dict[str, Any]] | None = None,
) -> ScopeEvidence:
    from agent_toolkit._atk import lane_create, lane_records
    from agent_toolkit._atk.loop import lane_presence, runner, selection
    from agent_toolkit._atk.wi import assignments, constants, frontmatter, listing_candidates

    key = scope.repository.key
    others = elsewhere(scope)
    ready = set(scope.readiness.ready).intersection(entry[0].name for entry in scope.candidates) - others
    registered = [record for _path, record in lane_create.slot_records(scope.repository)]
    here = selection.observer(runner.root())
    divisions = here.divisions(scope)
    checks = {
        path.name
        for path, _, text, _, _ in scope.entries
        if frontmatter.is_observation((frontmatter.parse_frontmatter(text) or ({}, ""))[0])
    }
    unassigned = set(divisions.names(listing_candidates.UNASSIGNED)).difference(
        checks, *(assignments.held_wis(record) for record in registered)
    )
    rows = lane_presence.resources()[0] if lane_rows is None else lane_rows
    usage = lane_presence.usage(scope, rows)
    live_lanes = {session for target, session in assigned.lane_worktrees if target == key}
    # 余る見込みを待つWIを、担当のいないWIとして知らせない。 pyfltr: allow-comment(判断の理由)
    expected = ready - scope.surplus_wis.intersection(divisions.names(listing_candidates.UNASSIGNED))
    unattended = _unattended(expected, divisions, usage, rows) if here.lanes_readable and key not in assigned.targets else ()
    overruns = ((), ())
    if any(state == constants.WI_STATE_PROCESSING and kind == constants.WI_TYPE_AWI for _, _, _, state, kind in scope.entries):
        overruns = time_overruns(
            scope,
            processing_times(scope.private_notes, now, scope.revision or "HEAD"),
            now,
            completed=others,
        )
    return ScopeEvidence(
        ready,
        unassigned,
        live_lanes,
        unattended,
        overruns,
        tuple(
            frozenset(lane_records.allocation(record)["lane_wis"])
            for record in registered
            if not assignments.is_surplus(record)
        ),
        divisions,
        usage,
    )
