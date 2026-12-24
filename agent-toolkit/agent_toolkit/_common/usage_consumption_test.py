from __future__ import annotations

import pytest

from agent_toolkit._common import usage_consumption

_RESET = 2_000_000_000.0
_WEEK = 7 * 86400


def _total(*values: tuple[str, float] | tuple[str, float, float | None], restarts: bool = True) -> float:
    rows = [
        usage_consumption.Observation(stamp, value[0], value[2] if len(value) == 3 else _RESET, value[1])
        for stamp, value in enumerate(values)
    ]
    return sum(row.percent for row in usage_consumption.increases(rows) if restarts or not row.restarted)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ((50, 49, 50), 0),
        # 揺れが続いて合計が1%を超えても、回復とはみなさない。  pyfltr: allow-comment
        ((50, 49.3, 48.6, 50, 51), 1),
        # 揺れの幅が観測した最大の1.0を少し超えても、使用率の全部を消費に数えない。  pyfltr: allow-comment
        ((10, 8.9, 10, 8.9, 10.5), 0.5),
        ((60, 55, 60, 61), 1),
        ((3, 0.5, 3, 4), 1),
        ((99, 0, 2), 2),
        ((97, 99, 0, 2), 4),
        ((97, 99, 1, 3), 5),
        ((99, 0, 50, 0, 3), 53),
        ((), 0),
        ((40,), 0),
    ],
)
def test_wobble_is_ignored_and_recovery_restarts_from_zero(values, expected):
    assert _total(*(("weekly_all", used) for used in values)) == pytest.approx(expected)


def test_first_value_after_reset_counts_from_zero_and_can_be_excluded():
    values = [("weekly_all", 90, _RESET), ("weekly_all", 5, _RESET + _WEEK), ("weekly_all", 7, _RESET + _WEEK)]
    assert _total(*values) == 7
    assert _total(*values, restarts=False) == 2


@pytest.mark.parametrize("reset", [_RESET + 2, _RESET - 1, None])
def test_moved_or_missing_reset_time_stays_in_the_same_window(reset):
    assert _total(("weekly_all", 10, _RESET), ("weekly_all", 12, reset), ("weekly_all", 13, _RESET)) == 3


def test_reset_time_that_arrives_late_does_not_start_another_window():
    assert _total(("a", 90, _RESET), ("a", 3, None), ("a", 5, _RESET + _WEEK)) == 5


def test_late_value_of_the_previous_window_does_not_count_again():
    late = [("a", 90, _RESET), ("b", 89, _RESET), ("a", 3, _RESET + _WEEK), ("b", 90, _RESET), ("a", 4, _RESET + _WEEK)]
    assert _total(*late) == 4


def test_two_names_of_one_window_count_consumption_and_recovery_once():
    values = [("a", 97), ("b", 96), ("a", 99), ("b", 98), ("a", 0), ("b", 98), ("a", 4), ("b", 3), ("a", 5), ("b", 4)]
    assert _total(*values) == 2 + 5


def test_name_whose_recovery_looks_like_wobble_is_used_again():
    assert _total(("a", 4), ("b", 3), ("a", 0), ("b", 3), ("b", 0), ("b", 1), ("b", 6)) == 6
