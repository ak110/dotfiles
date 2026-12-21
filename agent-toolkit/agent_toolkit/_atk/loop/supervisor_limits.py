"""サブスクリプションの利用上限に起因する停止の判定。  pyfltr: allow-comment

上限の間に代わりの接続で動いた会話が止まり続けても、枠のリセットで戻り、ユーザーの操作は要らない。
2026-12-14、この停止で意味の分からないUWIがユーザーへ届いた。上限が原因と示せない停止は含めず、今のままUWIで知らせる。
"""

from __future__ import annotations

from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import FAILURE_WINDOW_SECONDS, SessionInfo, State
from agent_toolkit._common import claude_quota_guard, codex_reserve
from agent_toolkit._common.claude_connection import API_KINDS


def observed_reset(engine: str, now: float) -> float | None:
    """`engine`のサブスクリプションの上限到達を観測していれば、復旧を見込む時刻を返す。  pyfltr: allow-comment"""
    if engine == "claude":
        return claude_quota_guard.limit_reached_reset(now=now)
    if engine == "codex":
        limit = codex_reserve.limit_reached(now=now)
        return None if limit is None else limit.resets_at
    return None


def record_stop(state: State, now: float, info: SessionInfo | None) -> None:
    """数えた停止のうち、利用上限に起因するものを残す。  pyfltr: allow-comment

    後任の起動で外したengine（`rejected_engines`）は、残高不足や週次枠の保護も含むため根拠にしない。
    """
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
    """数えた停止がすべて利用上限に起因する時だけ、原因と復旧の見込みを返す。  pyfltr: allow-comment"""
    if not state.limit_stops or len(state.limit_stops) != len(state.failures):
        return None
    releases: dict[str, float] = {}
    for _, engine, until in state.limit_stops:
        releases[engine] = max(until, releases.get(engine, until))
    limits = "、".join(
        f"{engine}のサブスクリプションの利用上限（復旧の見込み {clock(until)}）" for engine, until in sorted(releases.items())
    )
    return f"{limits}の間に、代わりの接続のセッションが続けて失敗した"
