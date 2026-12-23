from __future__ import annotations

import pytest

from agent_toolkit._atk.loop import assignment
from agent_toolkit._atk.loop.assignment import Assignment, Candidate, Lane, Target


def _rows(*names: str, priority: str = "normal") -> tuple[Candidate, ...]:
    return tuple(Candidate(name, priority) for name in names)


def _names(targets: list[Target]) -> list[str]:
    return [row.name for group in assignment.queue(targets) for row in group.members]


def _next(*targets: Target) -> Assignment | None:
    return assignment.following(targets, assignment.queue(targets))


def test_queue_orders_every_repository_by_priority_then_age() -> None:
    a = Target("a", (*_rows("1", "5"), *_rows("2", priority="low"), *_rows("7", priority="high")))
    b = Target("b", (*_rows("3", "4"), *_rows("0", priority="low")))
    assert _names([a, b]) == ["7", "1", "3", "4", "5", "0", "2"]


def test_a_dependent_group_takes_its_highest_priority_and_oldest_name() -> None:
    urgent = Candidate("6", "high", ("4",))
    old = Candidate("1", prerequisites=("5",))
    target = Target("a", (urgent, old, *_rows("2", "4", "5")))
    assert _names([target]) == ["4", "6", "5", "1", "2"], "先行から並べ、組ごと先に出す"


def test_a_group_over_the_lane_size_is_cut_from_its_prerequisites() -> None:
    names = [f"{number:02}" for number in range(14, 0, -1)]
    chain = tuple(Candidate(name, prerequisites=(before,)) for before, name in zip(names, names[1:], strict=False))
    found = _next(Target("a", (*_rows(names[0]), *chain)))
    assert found == Assignment("a", tuple(names[: assignment.LANE_WIS]), None)


def test_waiting_on_anything_outside_the_queue_keeps_the_wi_out() -> None:
    behind = Candidate("2", prerequisites=("elsewhere",))
    target = Target("a", (behind, Candidate("3", prerequisites=("2",)), *_rows("4")))
    assert _names([target]) == ["4"]


def test_a_wi_behind_a_running_lane_joins_that_lane() -> None:
    first, second = Lane("first", frozenset({"p"})), Lane("second", frozenset({"q"}))
    joining, split = Candidate("1", prerequisites=("p",)), Candidate("2", prerequisites=("p", "q"))
    target = Target("a", (joining, split, *_rows("3")), (first, second), full=True)
    assert _names([target]) == ["1", "3"], "先行が2本に分かれるWIは待つ"
    assert _next(target) == Assignment("a", ("1",), first)


@pytest.mark.parametrize(
    ("count", "used", "full", "expected"),
    [
        (7, 5, False, ("lane", 7)),
        (7, 9, False, ("lane", 3)),
        (8, 5, False, ("new", 8)),
        (15, 5, False, ("new", 12)),
        (8, 5, True, ("lane", 7)),
        (3, None, False, ("new", 3)),
        (3, None, True, None),
    ],
)
def test_small_sets_join_an_accepting_lane(count: int, used: int | None, full: bool, expected: tuple[str, int] | None) -> None:
    lanes = () if used is None else (Lane("lane", frozenset(f"w{number}" for number in range(used))),)
    found = _next(Target("a", _rows(*(f"{number:02}" for number in range(count))), lanes, full))
    assert (None if found is None else (found.lane.key if found.lane else "new", len(found.names))) == expected


def test_interleaved_repositories_are_assigned_from_the_oldest_wi() -> None:
    a, b = Target("a", _rows("1", "3", "5")), Target("b", _rows("2", "4", "6"))
    assert _next(a, b) == Assignment("a", ("1", "3", "5"), None)
    assert _next(Target("a", ()), b) == Assignment("b", ("2", "4", "6"), None)
    assert _next(Target("a", a.candidates, full=True), b) == Assignment("b", ("2", "4", "6"), None), "上限の対象は次へ進む"
    assert _next(Target("a", a.candidates, full=True)) is None and _next(Target("a", ())) is None
