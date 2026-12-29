"""順番を選ぶ判断を残すと、着手できるWIが後から登録したWIに追い越されて残り続けるため、列の上から決める。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Iterator, Sequence

from agent_toolkit._atk.wi.constants import WI_PRIORITIES

LANE_WIS = 12
LANE_MINIMUM = 8


@dataclasses.dataclass(frozen=True)
class Candidate:
    name: str
    priority: str = "normal"
    prerequisites: tuple[str, ...] = ()

    @property
    def order(self) -> tuple[int, str]:
        return [str(value) for value in WI_PRIORITIES].index(self.priority), self.name


@dataclasses.dataclass(frozen=True)
class Lane:
    key: str
    remaining: frozenset[str]
    submitting_since: str | None = None
    expiring: str | None = None

    @property
    def room(self) -> int:
        return LANE_WIS - len(self.remaining)

    @property
    def addable(self) -> bool:
        return self.submitting_since is None and self.expiring is None


@dataclasses.dataclass(frozen=True)
class Target:
    key: str
    candidates: tuple[Candidate, ...]
    lanes: tuple[Lane, ...] = ()
    full: bool = False


@dataclasses.dataclass(frozen=True)
class Group:
    target: str
    members: tuple[Candidate, ...]
    lane: Lane | None = None

    @property
    def order(self) -> tuple[int, str]:
        return min(member.order[0] for member in self.members), min(member.name for member in self.members)


@dataclasses.dataclass(frozen=True)
class Assignment:
    target: str
    names: tuple[str, ...]
    lane: Lane | None


def urgent(target: Target) -> Target:
    return dataclasses.replace(target, candidates=tuple(row for row in target.candidates if row.priority == "high"))


def _startable(target: Target) -> dict[str, Candidate]:
    rows = {row.name: row for row in target.candidates}
    held = {name for lane in target.lanes for name in lane.remaining}
    while waiting := [
        row.name for row in rows.values() if any(name not in rows and name not in held for name in row.prerequisites)
    ]:
        for name in waiting:
            del rows[name]
    return rows


def _connected(rows: dict[str, Candidate]) -> Iterator[set[str]]:
    links: dict[str, set[str]] = {name: set() for name in rows}
    for row in rows.values():
        for name in links.keys() & set(row.prerequisites):
            links[row.name].add(name)
            links[name].add(row.name)
    left = set(rows)
    while left:
        found, reached = set[str](), {left.pop()}
        while reached:
            found.add(name := reached.pop())
            reached |= links[name] - found
        left -= found
        yield found


def _from_prerequisites(rows: Collection[Candidate]) -> tuple[Candidate, ...]:
    ordered: list[Candidate] = []
    left = sorted(rows, key=lambda row: row.order)
    while left:
        names = {row.name for row in left}
        row = next((row for row in left if names.isdisjoint(row.prerequisites)), left[0])
        ordered.append(row)
        left.remove(row)
    return tuple(ordered)


def queue(targets: Sequence[Target]) -> list[Group]:
    groups = []
    for target in targets:
        rows = _startable(target)
        for names in _connected(rows):
            members = [rows[name] for name in names]
            outside = {name for row in members for name in row.prerequisites} - names
            lanes = [lane for lane in target.lanes if lane.remaining & outside]
            if len(lanes) < 2:
                groups.append(Group(target.key, _from_prerequisites(members), lanes[0] if lanes else None))
    return sorted(groups, key=lambda group: (*group.order, group.target))


def following(targets: Sequence[Target], groups: Sequence[Group]) -> Assignment | None:
    by_key = {target.key: target for target in targets}
    for key in dict.fromkeys(group.target for group in groups):
        target = by_key[key]
        own = [group for group in groups if group.target == key and (group.lane is None or group.lane.addable)]
        if not own:
            continue
        if (lane := own[0].lane) is not None:
            names = [row.name for group in own if group.lane == lane for row in group.members]
            return Assignment(key, tuple(names[: lane.room]), lane)
        names = [row.name for group in own if group.lane is None for row in group.members]
        addable = [lane for lane in target.lanes if lane.addable]
        roomy = max(addable, key=lambda lane: lane.room, default=None)
        if roomy is not None and (target.full or len(names) < LANE_MINIMUM):
            return Assignment(key, tuple(names[: roomy.room]), roomy)
        if not target.full:
            return Assignment(key, tuple(names[:LANE_WIS]), None)
    return None
