from __future__ import annotations

import dataclasses
import datetime
import pathlib
from collections.abc import Iterable, Mapping
from typing import Any, TypedDict

from agent_toolkit._atk.wi import branches, constants, entries, entry_index, readiness, uwi_scan
from agent_toolkit._git import remote as git_remote
lazy from agent_toolkit._atk.loop import runner, selection
lazy from agent_toolkit._atk.wi import listing_candidates


class Progress(TypedDict):
    ready: bool
    division: str | None
    blocked: bool
    blocked_reason: str | None
    startable_together: bool
    waiting_for_answer: bool


@dataclasses.dataclass(frozen=True)
class Queue:
    result: readiness.ReadinessResult = dataclasses.field(default_factory=readiness.ReadinessResult)
    divisions: Mapping[str, str] = dataclasses.field(default_factory=dict)
    snapshot: tuple[entries.EntryRecord, ...] = ()
    scopes: tuple[tuple[listing_candidates.RepositorySnapshot, listing_candidates.Divisions], ...] = ()
    here: selection.Observer | None = None
    complete: bool = True

    def of(self, entry: entry_index.IndexedEntry) -> Progress:
        name = entry.path.name
        processable = entry.state in constants.WI_PROCESSABLE_STATES
        answered = entry.kind != constants.WI_TYPE_UWI or uwi_scan.is_uwi_answered(entry.text)
        reason = self.result.blocked_reasons.get(name) if processable and answered else None
        return {
            "ready": processable and name in self.result.ready,
            "division": self.divisions.get(name),
            "blocked": reason is not None or (processable and answered and name in self.result.unconfirmed_branches),
            "blocked_reason": reason,
            "startable_together": reason is not None and name in self.result.startable_together,
            "waiting_for_answer": reason is not None and name in self.result.unanswered_uwi_waits,
        }


def observe(
    private_notes: pathlib.Path,
    scanned: list[entry_index.IndexedEntry],
    registry: branches.Registry,
    *,
    target_repo: str | None = None,
    target_branch: str | None = None,
    resolver_cache: dict[str, str | None] | None = None,
    now: datetime.datetime | None = None,
) -> Queue:
    cache: dict[str, str | None] = {} if resolver_cache is None else resolver_cache
    snapshot = readiness.snapshot_from_index(scanned, resolver_cache=cache)
    calculated = readiness.calculate_readiness(
        private_notes,
        git_remote.canonical_repo(target_repo, cache) if target_repo else None,
        now=now,
        snapshot=snapshot,
        branch_settings=registry,
        target_branch=target_branch,
        resolver_cache=cache,
    )
    here = selection.observer(runner.root())
    repositories = listing_candidates.configured_repo_snapshot(
        private_notes, entries=snapshot, branch_settings=registry, partial_results=True, now=now
    )
    scopes = tuple((scope, here.divisions(scope)) for scope in repositories if scope.problem is None)
    divisions = {name: division for _scope, found in scopes for name, division in found.of.items()}
    return Queue(calculated, divisions, snapshot, scopes, here, complete=len(scopes) == len(repositories))


def state_counts(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    counts = {"unstarted": 0, "waiting": 0, "processing": 0}
    for row in rows:
        if row["kind"] == "uwi" and row.get("answered") is not True:
            continue
        if row["state"] == "processing":
            counts["processing"] += 1
        elif row["state"] == "inbox" and row["kind"] in {"awi", "uwi"}:
            waiting = (row["blocked"] and not row["startable_together"]) or row["division"] == listing_candidates.PUBLISHER_WAIT
            counts["waiting" if waiting else "unstarted"] += 1
    return counts
