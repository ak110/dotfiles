import os
import pathlib

import pytest

from agent_toolkit._common import file_times

_SECOND = 1_000_000_000


@pytest.mark.parametrize(
    ("written", "moment", "expected"),
    [(1000.8, 1000.3, True), (1000.3, 1000.8, True), (1001.2, 1000.8, True), (999.9, 1000.3, False)],
)
def test_write_in_the_same_second_may_be_later_when_times_are_whole_seconds(
    tmp_path: pathlib.Path, written: float, moment: float, expected: bool
) -> None:
    path = tmp_path / "file"
    path.touch()
    os.utime(path, (int(written), int(written)))
    assert file_times.maybe_written_after(path.stat(), moment) is expected
    assert file_times.settled(int(written) * _SECOND, read_started_ns=int(moment * _SECOND)) is not expected


@pytest.mark.parametrize(
    ("written_ns", "expected"), [(1000_200_000_000, True), (1000_799_000_000, False), (1000_900_000_000, False)]
)
def test_fractional_times_are_compared_within_the_second(written_ns: int, expected: bool) -> None:
    assert file_times.settled(written_ns, read_started_ns=1000_800_000_000) is expected


def test_one_recent_stamp_makes_the_content_unsettled() -> None:
    assert file_times.settled(998 * _SECOND, 999 * _SECOND, read_started_ns=1000 * _SECOND)
    assert not file_times.settled(998 * _SECOND, 1000 * _SECOND, read_started_ns=1000 * _SECOND)
