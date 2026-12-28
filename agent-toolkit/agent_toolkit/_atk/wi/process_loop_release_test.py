from __future__ import annotations

import pathlib
import time

import pytest

from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._testing import scheduled_release_support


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
def test_release_cutoff_selects_the_slot_whose_cutoff_passed_last(
    tmp_path: pathlib.Path, now: float, expected_slot: float
) -> None:
    release = process_loop_release.settings(scheduled_release_support.configure(tmp_path))
    assert release is not None
    cutoff, slot = release.last_cutoff(now)

    assert slot == expected_slot
    assert cutoff == expected_slot - 3600


def test_a_midnight_slot_is_cut_off_on_the_previous_day(tmp_path: pathlib.Path) -> None:
    text = scheduled_release_support.PYPROJECT.replace("03:00:00, 08:00:00", "00:30:00")
    (tmp_path / "pyproject.toml").write_text(text, encoding="utf-8")
    release = process_loop_release.settings(tmp_path)
    assert release is not None
    assert release.last_cutoff(_local(8, 23, 30)) == (_local(8, 23, 30), _local(9, 0, 30))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("[03:00:00,", '["03:00",'),
        ("cutoff-minutes = 60", "cutoff-minutes = 1441"),
        ('guide = "docs/scheduled.md"', ""),
    ],
)
def test_broken_settings_are_refused(tmp_path: pathlib.Path, before: str, after: str) -> None:
    text = scheduled_release_support.PYPROJECT
    assert before in text
    (tmp_path / "pyproject.toml").write_text(text.replace(before, after), encoding="utf-8")
    with pytest.raises(ValueError, match="scheduled-release"):
        process_loop_release.settings(tmp_path)


def test_a_repository_without_the_settings_has_no_schedule(tmp_path: pathlib.Path) -> None:
    assert process_loop_release.settings(tmp_path) is None
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    assert process_loop_release.settings(tmp_path) is None
