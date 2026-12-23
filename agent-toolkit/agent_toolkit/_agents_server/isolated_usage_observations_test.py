from __future__ import annotations

import pathlib
import sqlite3

import pytest

from agent_toolkit._common import (
    claude_quota_guard,
    runtime_environment,
    storage_locations,
    usage_observation,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def test_copied_usage_observations_db_drives_the_guard_in_isolated_storage(
    tmp_path: pathlib.Path,
) -> None:
    source_root = tmp_path / "real-storage"
    isolated_root = tmp_path / "isolated-storage"
    now = 1_800_000_000.0
    resets_at = now + 5 * 86400.0
    source_caller = runtime_environment.CallerContext({storage_locations.STORAGE_ROOT_ENV: str(source_root)}, tmp_path)
    with runtime_environment.bind(source_caller):
        usage_observation.observe(
            [
                usage_observation.QuotaWindow(
                    engine="claude",
                    account="acct-1",
                    window_id="seven_day",
                    used_percent=24.0,
                    resets_at=resets_at,
                    observed_at=now - 4 * 3600.0,
                    contract="max",
                    duration_seconds=7 * 86400.0,
                )
            ],
        )
        usage_observation.observe(
            [
                usage_observation.QuotaWindow(
                    engine="claude",
                    account="acct-1",
                    window_id="seven_day",
                    used_percent=25.0,
                    resets_at=resets_at,
                    observed_at=now - 60.0,
                    contract="max",
                    duration_seconds=7 * 86400.0,
                )
            ],
        )
        source_db = usage_observation._database_path(usage_observation.state_dir())
        _expected_window, expected_prediction = claude_quota_guard.observed(now=now)

    dst_db = isolated_root / "state" / "agent-toolkit" / "usage-observations.sqlite3"
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source_db.resolve()}?mode=ro", uri=True)
    dst = sqlite3.connect(dst_db)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    isolated_caller = runtime_environment.CallerContext({storage_locations.STORAGE_ROOT_ENV: str(isolated_root)}, tmp_path)
    with runtime_environment.bind(isolated_caller):
        _actual_window, actual_prediction = claude_quota_guard.observed(now=now)

    assert actual_prediction == expected_prediction
    assert actual_prediction.kind == "sufficient"
