from __future__ import annotations

from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import FAILURE_WINDOW_SECONDS, SessionInfo, State
from agent_toolkit._common import claude_quota_guard, codex_reserve
from agent_toolkit._common.claude_connection import API_KINDS


def observed_reset(engine: str, now: float) -> float | None:
    if engine == "claude":
        return claude_quota_guard.limit_reached_reset(now=now)
    if engine == "codex":
        limit = codex_reserve.limit_reached(now=now)
        return None if limit is None else limit.resets_at
    return None


def record_stop(state: State, now: float, info: SessionInfo | None) -> None:
    state.limit_stops = [stop for stop in state.limit_stops if now - stop[0] < FAILURE_WINDOW_SECONDS]
    if (
        info is not None
        and info.status == "failed"
        and info.engine is not None
        and info.connection in API_KINDS
        and not info.authentication_failed
        and (until := observed_reset(info.engine, now)) is not None
    ):
        state.limit_stops.append([now, info.engine, until])


def cause(state: State) -> str | None:
    if not state.limit_stops or len(state.limit_stops) != len(state.failures):
        return None
    releases: dict[str, float] = {}
    for _, engine, until in state.limit_stops:
        releases[engine] = max(until, releases.get(engine, until))
    limits = "、".join(
        f"{engine}のサブスクリプションの利用上限（復旧の見込み {clock(until)}）" for engine, until in sorted(releases.items())
    )
    return f"{limits}の間に、代わりの接続のセッションが続けて失敗した"
