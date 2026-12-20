import pytest

from agent_toolkit._atk.loop import lane_presence


def test_only_stopped_actionable_lanes() -> None:
    running, idle = lane_presence.classify(
        [
            {"lane": "lane-01", "worker_running": True, "remaining_wis": ["ready"]},
            {"lane": "lane-02", "worker_running": False, "remaining_wis": ["wait"]},
            {"lane": "lane-03", "worker_running": False, "remaining_wis": ["wait", "ready"]},
        ],
        {"ready"},
    )
    assert running == ["lane-01"]
    assert len(idle) == 1 and "lane-03" in idle[0] and "wait" not in idle[0]
    with pytest.raises(ValueError, match="自動"):
        lane_presence.report("## 進行中の変更\nlane-03が続行中", running, idle)
    assert "担当停止" in lane_presence.report("## 進行中の変更\n画面の修正", running, idle)
