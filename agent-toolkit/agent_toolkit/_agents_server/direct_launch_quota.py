"""`claude -p`・`codex exec`を直接起動する入口が、agents_serverと同じ利用枠の判定を通す。  pyfltr: allow-comment

判定はagents_serverの新規起動が使う関数（Claudeは`manager_start.check_claude_quota`、Codexは`codex_weekly_reserve.check_start`）をそのまま呼ぶ。
"""

from __future__ import annotations

import asyncio

from agent_toolkit._agents_server import backends, codex_weekly_reserve, manager_start

_CLAUDE_NEXT_ACTION = "枠のリセット後に同じ入口で起動し直す。agents_serverが新規起動を止めている間は、直接起動で枠を使わない。"


def blocked_reason(engine: str, model_type: str = "delegate") -> str | None:
    try:
        if engine == "claude":
            manager_start.check_claude_quota(model_type)
        elif engine == "codex":
            asyncio.run(codex_weekly_reserve.check_start(model_type))
        else:
            raise ValueError(f"未対応のengine: {engine}")
    except backends.StartCandidateUnavailable as error:
        next_action = _CLAUDE_NEXT_ACTION if engine == "claude" else error.next_action or _CLAUDE_NEXT_ACTION
        return f"{error.reason}\n次の操作: {next_action}"
    return None
