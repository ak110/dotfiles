"""定期の仕事の間隔と、その仕事が呼ぶCLIの省略間隔の関係。  pyfltr: allow-comment"""

from __future__ import annotations

from agent_toolkit._atk.loop import periodic
from agent_toolkit._atk.wi import process_loop_alerts


def test_check_alerts_does_not_skip_a_due_alerts_job() -> None:
    """省略間隔が仕事の間隔より長いと、期日に実行しても照会を省略したまま実施を記録する。  pyfltr: allow-comment"""
    alerts = next(job for job in periodic.JOBS if job.key == "alerts")
    assert alerts.interval >= process_loop_alerts.PERIODIC_INTERVAL_SECONDS
