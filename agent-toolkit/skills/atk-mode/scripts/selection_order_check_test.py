from __future__ import annotations

from typing import cast

import pytest
import selection_compact
from agent_toolkit._plan.selection import lane_bound


@pytest.mark.parametrize("dependent", [False, True])
def test_two_wis_fit_the_single_available_lane(dependent: bool) -> None:
    first, second = "08-later.md", "09-later.md"
    facts: list[dict[str, object]] = [
        {"filename": name, "type": "awi", "state": "inbox", "ready": True, "staleness": {"status": "current"}}
        for name in (first, second)
    ]
    if dependent:
        facts[1]["prerequisites"] = [first]
    items = [{"WI": name, "レーン": "lane-01"} for name in (first, second)]
    selected, count = selection_compact.compact_selection({"選定": items}, facts)
    assert count == 2 and lane_bound(count) == 1
    ordered = cast(list[dict[str, str]], selected["選定"])
    assert [row["WI"] for row in ordered] == [first, second]
    with pytest.raises(ValueError, match="同じレーン|レーン数が上限"):
        selection_compact.compact_selection({"選定": [items[0], {**items[1], "レーン": "lane-02"}]}, facts)
