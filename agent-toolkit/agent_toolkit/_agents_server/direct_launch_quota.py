"""`claude -p`・`codex exec`を直接起動する入口が、サブスクリプションの利用枠の保護判定を通す。  pyfltr: allow-comment

直接起動は委譲用の接続順を使わないため、サブスクリプション以外を使うと確かめられる場合を除き、
委譲用の接続順・接続限定によるスキップを通さずにサブスクリプションの保護判定を呼ぶ。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping

from agent_toolkit._agents_server import backends, codex_weekly_reserve, manager_start, manager_start_lifecycle
from agent_toolkit._atk import claude_connection, codex_connection

_CLAUDE_NEXT_ACTION = "枠のリセット後に同じ入口で起動し直す。agents_serverが新規起動を止めている間は、直接起動で枠を使わない。"


def blocked_reason(
    engine: str, model_type: str = "delegate", *, env: Mapping[str, str] | None = None, finishing: bool = False
) -> str | None:
    """起動を止める理由。`finishing`は着手済みの作業を仕上げる起動か。  pyfltr: allow-comment"""
    environment = os.environ if env is None else env
    try:
        if engine == "claude":
            if claude_connection.has_api_auth(environment):
                return None
            with manager_start_lifecycle.FINISHING_LAUNCH.set(finishing):
                manager_start.check_claude_subscription_quota(model_type)
        elif engine == "codex":
            if codex_connection.api_key_login(environment):
                return None
            asyncio.run(codex_weekly_reserve.check_direct_start(model_type))
        else:
            raise ValueError(f"未対応のengine: {engine}")
    except backends.StartCandidateUnavailable as error:
        next_action = _CLAUDE_NEXT_ACTION if engine == "claude" else error.next_action or _CLAUDE_NEXT_ACTION
        return f"{error.reason}\n次の操作: {next_action}"
    return None
