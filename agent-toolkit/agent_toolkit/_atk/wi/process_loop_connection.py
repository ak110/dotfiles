import contextlib
import subprocess
import sys
from collections.abc import Mapping

from agent_toolkit._atk import claude_connection, config_resolution, usage_refresh
from agent_toolkit._atk.wi import process_loop_log, process_loop_schedule


def check_live_connection(segment: float, connection: claude_connection.Connection, env: Mapping[str, str]) -> None:
    if connection.kind == "payg":
        reason = "none" if config_resolution.payg_budget_status("claude").allowed else "payg_budget"
    elif connection.kind == "subscription":
        try:
            claude_connection.configured_connection("payg", env=env, interactive=True)
        except ValueError:
            reason = "none"
        else:
            with contextlib.suppress(OSError, ValueError, subprocess.TimeoutExpired):
                usage_refresh.refresh_claude(connection, env)
            reason = config_resolution.claude_cli_subscription_reason()
    else:
        return
    if not process_loop_schedule.record_connection_switch(segment, connection.kind, reason):
        return
    explanation = {
        "payg_budget": "従量課金の週予算が無効または上限に到達",
        "imminent": "次の作業の区切りまでにサブスク枠が尽きる見込み",
        "reached": "サブスク枠の上限に到達",
    }[reason]
    print(f"Claude統括の接続を切替予定: {explanation}（進行中の操作の終了後）", file=sys.stderr, flush=True)
    process_loop_log.append("claude_connection_rotation", connection=connection.kind, reason=reason)
