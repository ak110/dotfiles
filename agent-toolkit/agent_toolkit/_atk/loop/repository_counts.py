from __future__ import annotations

import datetime
import logging
import pathlib
from collections.abc import Callable
from typing import Any, TypedDict

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import lane_presence, queue_progress, snapshot
from agent_toolkit._atk.wi import branches, constants, filters, frontmatter, uwi_scan
from agent_toolkit._atk.wi.entry_index import IndexedEntry

logger = logging.getLogger(__name__)

type Scan = Callable[[], tuple[list[IndexedEntry], list[dict[str, str]]]]


class Repository(TypedDict):
    name: str
    summary: str
    repo: str
    branch: str | None
    short_name: str | None
    counts: dict[str, int]
    lanes: dict[str, Any] | None


def _active_rows(queue: queue_progress.Queue, entries: list[IndexedEntry], registry: branches.Registry) -> list[dict[str, Any]]:
    rows = []
    for entry in entries:
        if entry.state not in constants.WI_ACTIVE_STATES or frontmatter.awaiting_observation(
            entry.kind, entry.state, entry.metadata
        ):
            continue
        repo = entry.metadata.get("target_repo")
        rows.append(
            {
                **queue.of(entry),
                "kind": entry.kind,
                "state": entry.state,
                "answered": entry.kind == constants.WI_TYPE_UWI
                and not uwi_scan.is_report(entry.text)
                and uwi_scan.is_uwi_answered(entry.text),
                "target_repo": repo,
                "branch": branches.target_branch(entry.metadata, repo, registry),
            }
        )
    return rows


def _counts(rows: list[dict[str, Any]], repo: str, branch: str | None) -> dict[str, int]:
    matcher = filters.TargetRepoMatcher(repo)
    return queue_progress.state_counts(
        row for row in rows if matcher.matches(row["target_repo"]) and (branch is None or row["branch"] == branch)
    )


def read(notes: pathlib.Path, scan: Scan, now: float) -> list[Repository]:
    entries, warnings = scan()
    if warnings:
        raise ValueError(f"件数を読めない: {warnings[0]['path']}: {warnings[0]['reason']}")
    registry = branches.registry()
    observed = queue_progress.observe(notes, entries, registry, now=datetime.datetime.fromtimestamp(now, tz=datetime.UTC))
    queue = snapshot.scan_queue(notes, now, entries, lane_rows=lane_presence.resources()[0], observed=observed)
    if queue is None or queue["repositories"] is None:
        raise ValueError("件数を読めない: リポジトリの設定かキューを読めない")
    targets = {item.key: item for item in config_settings.resolve_configured_repositories()}
    names = config_settings.repository_choices()[1]
    listed = _active_rows(observed, entries, registry)
    return [
        {
            "name": row["name"],
            "summary": row["summary"],
            "repo": (target := targets[row["target"]]).repo_id,
            "branch": target.branch,
            "short_name": names.get(target.repo_id),
            "counts": _counts(listed, target.repo_id, target.branch),
            "lanes": row["lanes"],
        }
        for row in queue["repositories"]
    ]


def repositories(notes: pathlib.Path, scan: Scan, now: float) -> list[Repository] | None:
    try:
        return read(notes, scan, now)
    except OSError, ValueError, KeyError, TypeError:
        logger.warning("process_loop_repositories_unavailable", exc_info=True)
        return None
