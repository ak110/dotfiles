from __future__ import annotations

from typing import Any, cast

import pytest
import selection_compact
from agent_toolkit._plan.selection import lane_bound

_REASON = "担当を起動できない。証拠は起動ログ。修正の配布後に解除する。"


def _facts() -> dict[str, dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {"filename": "01-old.md", "type": "awi", "state": "inbox", "ready": True},
        {"filename": "02-old.md", "type": "awi", "state": "inbox", "ready": True},
        {"filename": "03-old.md", "type": "awi", "state": "inbox", "ready": True},
        {"filename": "08-later.md", "type": "awi", "state": "inbox", "ready": True},
        {"filename": "09-later.md", "type": "awi", "state": "inbox", "ready": True},
        {"filename": "00-wait.md", "type": "awi", "state": "inbox", "ready": False},
        {"filename": "05-answered.md", "type": "uwi", "state": "inbox", "ready": True},
        {"filename": "04-processing.md", "type": "awi", "state": "processing", "ready": False},
    ]
    return {row["filename"]: row for row in rows}


@pytest.mark.parametrize("dependent", [False, True])
def test_two_wis_fit_the_single_available_lane(dependent: bool) -> None:
    first, second = "08-later.md", "09-later.md"
    facts = [dict(_facts()[name], staleness={"status": "current"}) for name in (first, second)]
    if dependent:
        facts[1]["prerequisites"] = [first]
    items = [{"WI": name, "レーン": "lane-01"} for name in (first, second)]
    selected, count = selection_compact.compact_selection({"選定": items}, facts)
    assert count == 2 and lane_bound(count) == 1
    ordered = cast(list[dict[str, str]], selected["選定"])
    assert [row["WI"] for row in ordered] == [first, second]
    with pytest.raises(ValueError, match="同じレーン|レーン数が上限"):
        selection_compact.compact_selection({"選定": [items[0], {**items[1], "レーン": "lane-02"}]}, facts)


def test_selection_keeps_oldest_order_in_initial_and_partial_selection() -> None:
    first, later = "01-old.md", "08-later.md"
    original = _facts()
    facts = [dict(original[name], staleness={"status": "current"}) for name in (first, later)]
    rows = [
        {"WI": first, "レーン": "lane-01"},
        {"WI": later, "レーン": "lane-01"},
    ]
    for names in (None, {first, later}):
        chosen, _ = selection_compact.compact_selection({"選定": rows}, facts, names=names)
        assert [row["WI"] for row in cast(list[dict[str, str]], chosen["選定"])] == [first, later]
        with pytest.raises(ValueError, match="通常順のWIは古い順"):
            selection_compact.compact_selection({"選定": rows[::-1]}, facts, names=names)
