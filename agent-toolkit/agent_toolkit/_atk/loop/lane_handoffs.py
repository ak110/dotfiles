from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from agent_toolkit._atk.wi import entry_index
from agent_toolkit._common import display_time

_BRANCH = re.compile(r"handoff/(?P<lane>.+)-[0-9a-f]{40}(?:[0-9a-f]{24})?")
"""ブランチの名前は`agent-toolkit/agent_toolkit/_atk/lane_handoff_draft.py`の`prepare`が付ける。 pyfltr: allow-comment(連動先)"""


class Entered(NamedTuple):
    at: float
    wi_count: int
    branch: str


def entered(entries: Iterable[entry_index.IndexedEntry], now: float) -> dict[str, Entered]:
    """渡した変更が統合先に入ったレーンを、採用されたWIに残るブランチから求める。

    仕上がりの記録は登録と一緒に消えるため、使わない。
    マージキューから戻された変更は、渡し直したブランチだけがWIに残る。 pyfltr: allow-comment(判断の理由)
    """
    adopted: dict[tuple[str, str], list[float]] = {}
    for entry in entries:
        branch = entry.metadata.get("merge_branch")
        if entry.state != "adopted" or not isinstance(branch, str) or (match := _BRANCH.fullmatch(branch)) is None:
            continue
        at = display_time.parse_or_utc(entry.metadata.get("adopted_at"))
        if at is not None and at.timestamp() <= now:
            adopted.setdefault((match["lane"], branch), []).append(at.timestamp())
    lanes: dict[str, Entered] = {}
    for (lane, branch), moments in adopted.items():
        found = Entered(max(moments), len(moments), branch)
        lanes[lane] = max(found, lanes.get(lane, found))
    return lanes
