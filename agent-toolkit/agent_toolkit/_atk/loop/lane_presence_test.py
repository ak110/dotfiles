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
    assert "担当停止" in lane_presence.report("## 進行中の変更\nlane-03で画面を直している", running, idle)
