import logging
from pathlib import Path

import pytest

from pytools._internal import log_format as _log_format


class TestFormatStatus:
    def test_basic(self):
        assert _log_format.format_status("target", "state") == "    target: state"

    def test_empty_state(self):
        assert _log_format.format_status("x", "") == "    x: "


def test_timed_records_the_duration_of_a_failed_operation_only_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("timed-test")
    with caplog.at_level("INFO"), pytest.raises(RuntimeError), _log_format.timed(logger, "取得"):
        raise RuntimeError
    (record,) = caplog.records
    assert record.getMessage() == "    内訳: 取得（0.0秒）"
    assert _log_format.is_log_only(record)


class TestHomeShort:
    def test_inside_home(self, tmp_path: Path):
        assert _log_format.home_short(tmp_path / ".config" / "x.toml", home=tmp_path) == "~/.config/x.toml"

    def test_home_itself(self, tmp_path: Path):
        assert _log_format.home_short(tmp_path, home=tmp_path) == "~"

    def test_outside_home(self, tmp_path: Path):
        outside = tmp_path / "etc" / "config"
        assert _log_format.home_short(outside, home=tmp_path / "user") == str(outside)

    def test_nested_path(self, tmp_path: Path):
        path = tmp_path / "a" / "b" / "c.txt"
        assert _log_format.home_short(path, home=tmp_path) == "~/a/b/c.txt"
