from __future__ import annotations

from typing import Literal

from agent_toolkit._atk import config_resolution
from agent_toolkit._common import claude_usage_limit, connection_limit

type Route = Literal["connection", "candidate", "wait"]


def routes(engine: str, limit_type: str | None) -> tuple[Route, ...]:
    if engine not in {"claude", "codex"}:
        raise ValueError(f"利用上限の待機方針がないエンジン: {engine}")
    if engine == "claude" and limit_type not in claude_usage_limit.WAIT_LIMIT_TYPES:
        return ()
    if (limit := connection_limit.current()) is not None and limit.engine == engine and limit.waits_on_exhaustion():
        return ("wait",)
    policy, origin = config_resolution.limit_policy_with_origin(engine)
    if policy.wait == "always" or (policy.wait == "five-hour" and limit_type == "five_hour"):
        return ("connection", "wait") if engine == "claude" and origin == "initial" else ("wait",)
    first = policy.continue_with or ("connection" if engine == "claude" else "candidate")
    ordered: tuple[Route, ...] = ("connection", "candidate") if first == "connection" else ("candidate", "connection")
    return (*ordered, "wait") if engine == "claude" else ordered


def should_wait(engine: str, limit_type: str | None) -> bool:
    chosen = routes(engine, limit_type)
    return "wait" in chosen and "candidate" not in chosen
