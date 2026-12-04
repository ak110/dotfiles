from __future__ import annotations

from typing import Any, cast

import pytest
import selection_compact
import selection_contract
from agent_toolkit._plan.selection import lane_bound

_REASON = "担当を起動できない。証拠は起動ログ。修正の配布後に解除する。"


def _facts() -> dict[str, dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {"filename": "01-old.md", "type": "awi", "state": "inbox", "ready": True},
        {"filename": "02-old.md", "type": "awi", "state": "inbox", "ready": True},
        {"filename": "03-old.md", "type": "awi", "state": "inbox", "ready": True},
        {
            "filename": "08-urgent.md",
            "type": "awi",
            "state": "inbox",
            "ready": True,
            "priority": "urgent",
            "priority_reason": _REASON,
        },
        {
            "filename": "09-urgent.md",
            "type": "awi",
            "state": "inbox",
            "ready": True,
            "priority": "urgent",
            "priority_reason": _REASON,
        },
        {
            "filename": "00-wait.md",
            "type": "awi",
            "state": "inbox",
            "ready": False,
            "priority": "urgent",
            "priority_reason": _REASON,
        },
        {"filename": "05-answered.md", "type": "uwi", "state": "inbox", "ready": True},
        {"filename": "04-processing.md", "type": "awi", "state": "processing", "ready": False},
    ]
    return {row["filename"]: row for row in rows}


def _required(facts: dict[str, dict[str, Any]]) -> set[str]:
    return facts.keys() - {"00-wait.md"}


def _check(facts: dict[str, dict[str, Any]], selected: set[str], excluded: set[str]):
    return selection_contract._confirm_exclusions(  # pylint: disable=protected-access
        {"除外候補": sorted(excluded)}, facts, selected, frozenset(), additional=False, full_candidates=False
    )


def test_all_ready_and_processing_candidates_are_accepted() -> None:
    facts = _facts()
    assert _check(facts, _required(facts), set()) == (set(), None)


def test_selecting_only_the_prefix_is_rejected() -> None:
    with pytest.raises(ValueError, match="02-old.md.*03-old.md"):
        _check(_facts(), {"05-answered.md", "04-processing.md", "01-old.md", "08-urgent.md"}, set())


def test_excluded_candidate_is_not_required() -> None:
    facts = _facts()
    excluded = {"01-old.md"}
    assert _check(facts, _required(facts) - excluded, excluded) == (excluded, None)


def test_urgent_without_reason_is_rejected() -> None:
    facts = _facts()
    facts["08-urgent.md"]["priority_reason"] = " "
    with pytest.raises(ValueError, match="08-urgent.md"):
        _check(facts, {"01-old.md"}, set())


@pytest.mark.parametrize(("urgent_first", "reason"), [(True, ""), (False, ""), (False, "01-old.mdの成果を先に使う")])
def test_selection_records_when_urgent_cannot_be_first(urgent_first: bool, reason: str) -> None:
    names = ["01-old.md", "08-urgent.md"]
    if urgent_first:
        names.reverse()
    original_facts = _facts()
    facts = [dict(original_facts[name], staleness={"status": "current"}) for name in names]
    items = [{"WI": name, "レーン": "lane-01"} for name in names]
    if reason:
        next(row for row in items if row["WI"] == "08-urgent.md")["優先着手できない理由"] = reason
        next(fact for fact in facts if fact["filename"] == "08-urgent.md")["prerequisites"] = ["01-old.md"]
    if not urgent_first and not reason:
        with pytest.raises(ValueError, match="urgentをlane-01の通常WIより先に置く"):
            selection_compact.compact_selection({"選定": items}, facts)
    else:
        selected, _ = selection_compact.compact_selection({"選定": items}, facts)
        ordered = cast(list[dict[str, str]], selected["選定"])
        assert [row["WI"] for row in ordered] == names
        assert ordered[-1].get("優先着手できない理由", "") == reason


@pytest.mark.parametrize("dependent", [False, True])
def test_two_urgent_wis_fit_the_single_available_lane(dependent: bool) -> None:
    first, second = "08-urgent.md", "09-urgent.md"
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


def test_regenerated_scope_uses_current_priority_without_new_arrival() -> None:
    first, second, new = "01-old.md", "02-old.md", "03-old.md"
    facts = [dict(_facts()[name], staleness={"status": "current"}) for name in (first, second, new)]
    facts[1].update(priority="urgent", priority_reason=_REASON)
    rows = [{"WI": name, "レーン": "lane-01"} for name in (second, first)]
    with pytest.raises(ValueError, match="着手できる候補に割当がない"):
        selection_compact.compact_selection({"選定": rows}, facts)
    scoped, _ = selection_compact.compact_selection({"選定": rows}, facts, names={first, second})
    assert [row["WI"] for row in cast(list[dict[str, str]], scoped["選定"])] == [second, first]
    with pytest.raises(ValueError, match="urgentをlane-01の通常WIより先"):
        selection_compact.compact_selection({"選定": rows[::-1]}, facts, names={first, second})


def test_stale_priority_keeps_oldest_order_in_initial_and_partial_selection() -> None:
    first, later = "01-old.md", "08-urgent.md"
    original = _facts()
    facts = [dict(original[name], staleness={"status": "current"}) for name in (first, later)]
    facts[1]["priority_reason"] = "以前の公開停止は復旧済み"
    rows = [
        {"WI": first, "レーン": "lane-01"},
        {"WI": later, "レーン": "lane-01", "優先着手できない理由": "公開ログで復旧を確認済み"},
    ]
    for names in (None, {first, later}):
        chosen, _ = selection_compact.compact_selection({"選定": rows}, facts, names=names)
        assert [row["WI"] for row in cast(list[dict[str, str]], chosen["選定"])] == [first, later]
        with pytest.raises(ValueError, match="通常順のWIは古い順"):
            selection_compact.compact_selection({"選定": rows[::-1]}, facts, names=names)
