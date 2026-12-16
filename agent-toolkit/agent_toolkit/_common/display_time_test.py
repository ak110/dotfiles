import datetime
import zoneinfo

import pytest

from agent_toolkit._common import display_time

TOKYO = zoneinfo.ZoneInfo("Asia/Tokyo")


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, "2026-12-01 13:50"),
        ({"seconds": True}, "2026-12-01 13:50:05"),
        ({"weekday": True}, "2026-12-01(火) 13:50"),
    ],
)
def test_epoch_seconds_are_shown_in_the_given_timezone_without_zone_marker(options, expected):
    epoch = datetime.datetime(2026, 12, 1, 4, 50, 5, 1000, tzinfo=datetime.UTC).timestamp()
    assert display_time.format_display_time(epoch, tz=TOKYO, **options) == expected


def test_aware_datetime_is_converted_and_crosses_the_date_boundary():
    moment = datetime.datetime(2026, 12, 1, 15, 5, 59, tzinfo=datetime.UTC)
    assert display_time.format_display_time(moment, tz=TOKYO) == "2026-12-02 00:05"
    assert display_time.format_display_time(moment, tz=datetime.UTC) == "2026-12-01 15:05"


@pytest.mark.parametrize("value", [None, float("nan"), float("inf")])
def test_missing_or_non_finite_value_is_unknown(value):
    assert display_time.format_display_time(value) == "不明"
    assert display_time.format_display_time(value, unknown="-") == "-"


def test_iso_text_is_shown_in_local_time_and_unparsable_text_is_kept():
    local = display_time.format_display_time(datetime.datetime(2026, 12, 1, 4, 50, 5, tzinfo=datetime.UTC), seconds=True)
    assert display_time.format_display_iso("2026-12-01T04:50:05Z", seconds=True) == local
    assert display_time.format_display_iso("2026-12-01T13:50:05+09:00", seconds=True) == local
    assert display_time.format_display_iso("壊れた値") == "壊れた値"
    assert display_time.format_display_iso("") == "不明"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("2026-12-01T13:50:05.001001+09:00", "2026-12-01 13:50:05.001001+09:00"),
        ("2026-12-01T01:20:05-03:30", "2026-12-01 01:20:05-03:30"),
        ("2026-12-01T04:50:05Z", "2026-12-01 04:50:05+00:00"),
        ("2026-12-01T04:50:05", "不明"),
    ],
)
def test_display_time_with_offset_preserves_source_offset_and_full_precision(source: str, expected: str) -> None:
    value = datetime.datetime.fromisoformat(source)
    assert display_time.format_display_time_with_offset(value) == expected
