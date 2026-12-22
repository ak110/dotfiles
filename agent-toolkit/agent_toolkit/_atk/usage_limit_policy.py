"""利用上限に達した作業を、待つか、どこで続けるかを期間配分の方針から決める。  pyfltr: allow-comment"""

from __future__ import annotations

from typing import Literal

from agent_toolkit._atk import config_resolution
from agent_toolkit._common import claude_usage_limit

type Route = Literal["connection", "candidate", "wait"]
"""続け方。同じ会話の別の接続、別の製品の候補への引き継ぎ、同じ接続の解除待ち。  pyfltr: allow-comment"""


def routes(engine: str, limit_type: str | None) -> tuple[Route, ...]:
    """上限に達した作業の続け方を試す順に返す。空なら上限として扱わず失敗にする。  pyfltr: allow-comment

    判断が待つと決めた上限では、別の接続（従量課金を含む）へ移らずに待つ。
    判断がない間のClaudeだけは、許可済みの別の接続を先に使い、なければ待つ。
    待たない方針で続ける先がなければ、Claudeは待ち、Codexは失敗にする。
    """
    if engine not in {"claude", "codex"}:
        raise ValueError(f"利用上限の待機方針がないengine: {engine}")
    if engine == "claude" and limit_type not in claude_usage_limit.WAIT_LIMIT_TYPES:
        return ()
    policy, origin = config_resolution.limit_policy_with_origin(engine)
    if policy.wait == "always" or (policy.wait == "five-hour" and limit_type == "five_hour"):
        return ("connection", "wait") if engine == "claude" and origin == "initial" else ("wait",)
    first = policy.continue_with or ("connection" if engine == "claude" else "candidate")
    ordered: tuple[Route, ...] = ("connection", "candidate") if first == "connection" else ("candidate", "connection")
    return (*ordered, "wait") if engine == "claude" else ordered


def should_wait(engine: str, limit_type: str | None) -> bool:
    """別の候補へ引き継がずに解除を待つ方針かを返す。  pyfltr: allow-comment"""
    chosen = routes(engine, limit_type)
    return "wait" in chosen and "candidate" not in chosen
