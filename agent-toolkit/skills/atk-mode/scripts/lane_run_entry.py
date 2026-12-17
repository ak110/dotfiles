"""`atk run-script lane-run`の入口。`_atk`から呼べない層にある利用枠の保護の判定を渡す。  pyfltr: allow-comment"""

from __future__ import annotations

from agent_toolkit._agents_server import direct_launch_quota
from agent_toolkit._atk import lane_run

if __name__ == "__main__":
    raise SystemExit(
        lane_run.main(blocked_reason=lambda finishing: direct_launch_quota.blocked_reason("claude", finishing=finishing))
    )
