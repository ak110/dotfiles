"""`running`のまま利用上限の解除を待つオーケストレーターを解除予定の後に扱う振る舞い。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物で置き換え、照会の判定は`atk agents show`の形から作る。
"""

from __future__ import annotations

import datetime
import pathlib

import pytest

from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import quota_failure

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _waiting(resets: float | None) -> quota_failure.Failure:
    error: dict[str, object] = {"type": "usage_limit", "limit_type": "five_hour", "elapsed_seconds": 60}
    if resets is not None:
        error["resets_at"] = datetime.datetime.fromtimestamp(resets, datetime.UTC).isoformat()
    failure = supervisor_records.quota({"status": "running", "engine": "claude", "api_error": error})
    assert failure is not None
    return failure


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def test_running_orchestrator_past_the_reset_is_replaced(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """2026-12-09、agents_serverが解除待ちを再開せず、誰もオーケストレーターを起こさなかった。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    resets = NOW + 3600
    ops.quota[orchestrator] = _waiting(resets)
    for at in (NOW + 10, resets - 1, resets + sv.USAGE_LIMIT_RESUME_GRACE_SECONDS - 1):
        assert supervisor.step(at, "gen-1") == "continue"
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped, "解除予定と猶予の前は待つ"

    assert supervisor.step(resets + sv.USAGE_LIMIT_RESUME_GRACE_SECONDS, "gen-1") == "continue"
    successor = supervisor.state.orchestrator
    assert ops.stopped == [orchestrator] and successor not in (None, orchestrator)
    assert supervisor.state.orchestrators[-1]["reason"] == "利用上限の解除予定を過ぎても再開しない"
    assert "excluded_engines" not in ops.arguments[-1], "解除後の上限では候補を変えない"
    assert not supervisor.state.failures, "利用上限の待ちは停止の回数に数えない"


def test_weekly_wait_and_unknown_reset_keep_the_running_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    for quota in (_waiting(NOW + 5 * 86400), _waiting(None)):
        ops.quota[orchestrator] = quota
        for at in (NOW + 10, NOW + 2 * 86400):
            assert supervisor.step(at, "gen-1") == "continue"
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped


def test_running_without_usage_wait_is_not_read_as_quota() -> None:
    assert supervisor_records.quota({"status": "running", "api_error": {"type": "overload"}}) is None
    assert supervisor_records.quota({"status": "running"}) is None
    failed = {"status": "failed", "api_error": {"type": "usage_limit", "resets_at": "2026-12-09T00:30:00+00:00"}}
    assert supervisor_records.quota(failed) is None, "解除待ちの欄は実行中の会話に限って読む"
