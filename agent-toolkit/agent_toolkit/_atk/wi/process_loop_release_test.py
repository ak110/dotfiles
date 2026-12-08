"""リリースの便の締切の算出の試験。  pyfltr: allow-comment"""

from __future__ import annotations

import time

import pytest

from agent_toolkit._atk.wi import process_loop_release


def _local(day: int, hour: int, minute: int = 0, second: int = 0) -> float:
    return time.mktime((2026, 12, day, hour, minute, second, 0, 0, -1))


@pytest.mark.parametrize(
    ("now", "expected_slot"),
    [
        pytest.param(_local(9, 1, 59, 59), _local(8, 22), id="before-cutoff-2"),
        pytest.param(_local(9, 2), _local(9, 3), id="at-cutoff-2"),
        pytest.param(_local(9, 2, 0, 1), _local(9, 3), id="after-cutoff-2"),
        pytest.param(_local(9, 0, 30), _local(8, 22), id="after-midnight"),
        pytest.param(_local(9, 6, 59, 59), _local(9, 3), id="before-cutoff-7"),
        pytest.param(_local(9, 7), _local(9, 8), id="at-cutoff-7"),
        pytest.param(_local(9, 10, 59, 59), _local(9, 8), id="before-cutoff-11"),
        pytest.param(_local(9, 11), _local(9, 12), id="at-cutoff-11"),
        pytest.param(_local(9, 15, 59, 59), _local(9, 12), id="before-cutoff-16"),
        pytest.param(_local(9, 16), _local(9, 17), id="at-cutoff-16"),
        pytest.param(_local(9, 20, 59, 59), _local(9, 17), id="before-cutoff-21"),
        pytest.param(_local(9, 21), _local(9, 22), id="at-cutoff-21"),
        pytest.param(_local(9, 23, 59, 59), _local(9, 22), id="before-midnight"),
    ],
)
def test_release_cutoff_selects_the_slot_whose_cutoff_passed_last(now: float, expected_slot: float) -> None:
    cutoff, slot = process_loop_release.release_cutoff(now)

    assert slot == expected_slot
    assert cutoff == expected_slot - 3600
