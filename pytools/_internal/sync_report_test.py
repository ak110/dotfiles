from unittest.mock import patch

import filelock
import pytest

from pytools._internal import sync_report


@pytest.mark.parametrize("error", [filelock.Timeout("report.lock"), OSError("disk full")])
def test_failed_report_warns(caplog: pytest.LogCaptureFixture, error: OSError) -> None:
    with patch.object(sync_report, "atomic_write", side_effect=error):
        sync_report.write_start("job", "start")
    assert str(error) in caplog.text
    assert "sync-report.json" in caplog.text
