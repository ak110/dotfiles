import datetime
import time

import pytest

from agent_toolkit._atk import run_skill_batch_targets
from agent_toolkit._atk.wi import add
from agent_toolkit._common import private_notes
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.session_evidence_support import local_time_jst  # noqa: F401

_NOW = datetime.datetime(2026, 12, 28, 3, tzinfo=datetime.UTC)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="時刻帯の変更はtime.tzsetがある環境だけを対象にする")
@pytest.mark.usefixtures("local_time_jst")
def test_meta_report_target_counts_an_entry_filed_an_hour_ago() -> None:
    notes = git_repository.init_repository(private_notes.default_private_notes())
    add.add_entries(
        notes,
        messages=["# 要求\n"],
        target_repo="github.com/example/recent",
        source=None,
        now=_NOW - datetime.timedelta(hours=1),
    )
    assert run_skill_batch_targets.meta_report_target(now=_NOW) == "github.com/example/recent"
