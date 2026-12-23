"""全リポジトリの候補を1列に並べ、次に割り当てるWIとレーンを決める。  pyfltr: allow-comment

順番を選ぶ判断を残すと、着手できるWIが後から登録したWIに追い越されて残り続けるため、列の上から決める。
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Iterator, Sequence

from agent_toolkit._atk.wi.constants import WI_PRIORITIES

LANE_WIS = 12
"""1レーンに割り当てる件数の上限。  pyfltr: allow-comment"""
LANE_MINIMUM = 8
"""受けられるレーンがある間、新しいレーンを作る件数の下限。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Candidate:
    name: str
    priority: str = "normal"
    prerequisites: tuple[str, ...] = ()
    """まだ終わっていない先行。  pyfltr: allow-comment"""

    @property
    def order(self) -> tuple[int, str]:
        return [str(value) for value in WI_PRIORITIES].index(self.priority), self.name


@dataclasses.dataclass(frozen=True)
class Lane:
    """追加を受けられる、この場所のレーン。  pyfltr: allow-comment"""

    key: str
    remaining: frozenset[str]

    @property
    def room(self) -> int:
        return LANE_WIS - len(self.remaining)


@dataclasses.dataclass(frozen=True)
class Target:
    """リポジトリと系統の1組。  pyfltr: allow-comment"""

    key: str
    candidates: tuple[Candidate, ...]
    lanes: tuple[Lane, ...] = ()
    full: bool = False
    """新しいレーンを作れないか。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Group:
    """依存でつながるWIの組。`members`は先行から並べる。  pyfltr: allow-comment"""

    target: str
    members: tuple[Candidate, ...]
    lane: Lane | None = None
    """先行を処理しているレーン。あれば、そのレーンへ足す。  pyfltr: allow-comment"""

    @property
    def order(self) -> tuple[int, str]:
        return min(member.order[0] for member in self.members), min(member.name for member in self.members)


@dataclasses.dataclass(frozen=True)
class Assignment:
    target: str
    names: tuple[str, ...]
    lane: Lane | None
    """足す先のレーン。なければ新しいレーンを作る。  pyfltr: allow-comment"""


def _startable(target: Target) -> dict[str, Candidate]:
    """先行の全部が、列の中か、追加を受けられる1本のレーンにある候補。  pyfltr: allow-comment"""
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
        # 循環する依存は候補から外れているが、残っても止まらないよう先頭から取る。  # pyfltr: allow-comment
        row = next((row for row in left if names.isdisjoint(row.prerequisites)), left[0])
        ordered.append(row)
        left.remove(row)
    return tuple(ordered)


def queue(targets: Sequence[Target]) -> list[Group]:
    """全部の対象の組を、組の中で最も高い優先度、最も古い登録の順に並べる。  pyfltr: allow-comment"""
    groups = []
    for target in targets:
        rows = _startable(target)
        for names in _connected(rows):
            members = [rows[name] for name in names]
            outside = {name for row in members for name in row.prerequisites} - names
            lanes = [lane for lane in target.lanes if lane.remaining & outside]
            # 先行が2本のレーンに分かれる組は、どちらかの統合を待つ。  # pyfltr: allow-comment
            if len(lanes) < 2:
                groups.append(Group(target.key, _from_prerequisites(members), lanes[0] if lanes else None))
    return sorted(groups, key=lambda group: (*group.order, group.target))


def following(targets: Sequence[Target], groups: Sequence[Group]) -> Assignment | None:
    """列の先頭の対象から、次の割り当てを1つ決める。始められるレーンがない対象は、列の次の対象へ進む。  pyfltr: allow-comment"""
    by_key = {target.key: target for target in targets}
    for key in dict.fromkeys(group.target for group in groups):
        target = by_key[key]
        own = [group for group in groups if group.target == key]
        if (lane := own[0].lane) is not None:
            names = [row.name for group in own if group.lane == lane for row in group.members]
            return Assignment(key, tuple(names[: lane.room]), lane)
        names = [row.name for group in own if group.lane is None for row in group.members]
        roomy = max(target.lanes, key=lambda lane: lane.room, default=None)
        if roomy is not None and (target.full or len(names) < LANE_MINIMUM):
            return Assignment(key, tuple(names[: roomy.room]), roomy)
        if not target.full:
            return Assignment(key, tuple(names[:LANE_WIS]), None)
    return None
