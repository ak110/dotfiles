from __future__ import annotations

from agent_toolkit._atk import config, launch_admission_port
from agent_toolkit._common import claude_quota_guard


def claude_guard_state(now: float, *, explain_release: bool = False) -> str | bool | None:
    launch_admission = launch_admission_port.admissions()

    if not config.claude_weekly_guard_enabled():
        return False
    window, prediction = claude_quota_guard.observed(now=now)
    if window is None or claude_quota_guard.stale(window, now=now):
        return None
    blocked = launch_admission.claude_new_work_block()
    if blocked is None:
        return None if prediction.kind in {"missing", "expired"} else False
    if blocked.cause == "reached":
        return "週の利用枠の保護（理由 上限到達）"
    estimate = claude_quota_guard.format_release_estimate(
        None if blocked.review_at is None else blocked.review_at.timestamp(), explain=explain_release
    )
    until = f"、{estimate}" if estimate else ""
    finishing = (
        "。レーンの担当などが起動する担当は仕上げとして止めない。オーケストレーターが着手済みの作業を仕上げる起動は"
        "`claude_quota_override`（`atk agents start`では`--claude-quota-override <理由>`）を付けて起動できる"
        if explain_release
        else ""
    )
    return (
        "週の利用枠の保護（理由 使用率が前回のリセットからの経過の割合を超えている。"
        f"従量課金の週予算がないため、process-loopの新しい作業をClaudeで始めない{until}）{finishing}"
    )


def claude_quota_pressed(now: float) -> bool:
    try:
        if isinstance(claude_guard_state(now), str):
            return True
        window, prediction = claude_quota_guard.observed(now=now)
        if window is None or claude_quota_guard.stale(window, now=now):
            return False
        return prediction.kind in {"reached", "exhausted"}
    except OSError, ValueError:
        return False
