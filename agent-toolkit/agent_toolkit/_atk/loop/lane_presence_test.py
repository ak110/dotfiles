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


def test_an_unreadable_lane_names_what_to_read_and_what_to_do():
    row = {
        "lane": "lane-02",
        "delete_action": "indeterminate",
        "reason": "読取権限がない",
        "record_path": "/state/lane-02.json",
        "next_action": "所有登録の読取権限を確認する",
    }
    [text] = lane_presence.unreadable([row, {"lane": "lane-01", "worker_running": True}])
    assert all(part in text for part in ("lane-02", row["reason"], row["record_path"], row["next_action"]))
