"""次の割り当てが使う、この場所のレーンの空きと、`atk lane create`のコマンド。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import pathlib
import shlex
from typing import Any

from agent_toolkit._atk.loop import assignment
from agent_toolkit._atk.wi import filters
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._common import private_notes
from agent_toolkit._common.wi_layout import entry_path
from agent_toolkit._git import command as git
lazy from agent_toolkit._atk.config_settings import ConfiguredRepository
lazy from agent_toolkit._atk.wi.listing_candidates import RepositorySnapshot

_COMMANDS_FILE = "scripts/lane-commands.json"


@dataclasses.dataclass(frozen=True)
class OwnLane:
    record: dict[str, Any] = dataclasses.field(repr=False)
    wis: tuple[str, ...] = ()
    """割当の全件。追加のコマンドには、処置を終えた分も含めて渡す。  pyfltr: allow-comment"""

    @property
    def title(self) -> str:
        return str(self.record.get("display_lane") or self.record["lane"])


def own_lanes(repository: ConfiguredRepository, supervisor_id: str | None) -> dict[assignment.Lane, OwnLane]:
    """追加を受けられるレーン。照合できない登録は、割り当ての失敗を避けるため受けられないとする。  pyfltr: allow-comment"""
    # lane_createとlane_runはWIのCLIを通じてこのモジュールの呼び出し元へ戻るため、使う時に読み込む。  # pyfltr: allow-comment
    from agent_toolkit._atk import lane_create, lane_records, lane_run  # noqa: PLC0415

    found: dict[assignment.Lane, OwnLane] = {}
    if supervisor_id is None:
        return found
    for path, record in lane_create.slot_records(repository):
        try:
            if record.get("ready") is not True or record.get("selection_file") is not None or lane_run.is_running(path, record):
                continue
            owner, wis = lane_records.lane_wi_ownership(record, frozenset({supervisor_id}))
            state = lane_records.allocation(dict(record))
            lane = assignment.Lane(str(path), frozenset(wis) - set(state["processed_wis"]))
            if owner != "owned" or state["integrated"] or lane.room <= 0 or _only_merges(lane.remaining):
                continue
            lane_create.require_addable(record, lane_records.caller_sessions() | {supervisor_id})
        except OSError, ValueError, KeyError:
            continue
        found[lane] = OwnLane(record, tuple(wis))
    return found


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

    return len(lane_create.slot_records(snapshot.repository)) >= snapshot.lane_limit


def _procedure(worktree: pathlib.Path, branch: str) -> list[str]:
    listed = git.run(
        ["-C", str(worktree), "ls-tree", "--name-only", branch, "--", _COMMANDS_FILE],
        capture_output=True,
        text=True,
        check=False,
    )
    return ["--commands-file", str(worktree / _COMMANDS_FILE)] if listed.stdout.strip() else []


def command(repository: ConfiguredRepository, names: tuple[str, ...], lane: OwnLane | None) -> str:
    """そのまま実行できる`atk lane create`のコマンド。  pyfltr: allow-comment"""
    if lane is not None:
        target = ["--repo", str(lane.record["repo"]), "--base-branch", str(lane.record["base_branch"])]
        names = (*lane.wis, *(name for name in names if name not in lane.wis))
        extra: list[str] = []
    elif repository.branch is not None:
        target = ["--repo", str(repository.worktree), "--base-branch", repository.branch]
        extra = _procedure(repository.worktree, f"refs/heads/{repository.branch}")
    else:
        target = ["--integration-worktree", str(repository.worktree)]
        extra = _procedure(repository.worktree, "HEAD")
    key = str(lane.record["lane"]) if lane is not None else f"lane-{names[0].removesuffix('.md')}"
    wis = [value for name in names for value in ("--wi", name)]
    return shlex.join(["atk", "lane", "create", *target, "--lane", key, *wis, *extra])
