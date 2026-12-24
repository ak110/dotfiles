from __future__ import annotations

from collections.abc import Iterable

from agent_toolkit._atk import payg_launch
from agent_toolkit._atk.loop import supervisor_budget
from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import FAILURE_WINDOW_SECONDS, SessionInfo, State
from agent_toolkit._common import quota_failure

CHECK_SECONDS = 300


def record_failure(state: State, quota: quota_failure.Failure, until: float) -> None:
    """Claudeは全接続の不成立に接続ごとの内訳を付けるため、内訳に従量課金がなければ従量課金は拒否されていない。
    他のengineの失敗は内訳を持たない。 pyfltr: allow-comment(判断の理由)
    """
    if quota.engine is not None and (quota.engine != "claude" or "payg" in quota.connections):
        state.rejected_payg[quota.engine] = until


def record_launch(state: State, engines: Iterable[str], until: float) -> None:
    for engine in engines:
        state.rejected_payg[engine] = until


def record_request(state: State, engines: Iterable[str]) -> None:
    given = sorted(engines)
    previous = state.launch_payg
    if previous is not None and previous["attempt"] == state.launch_attempt:
        given = [engine for engine in given if engine in previous["engines"]]
    state.launch_payg = {"attempt": state.launch_attempt, "engines": given}


def record_stop(state: State, now: float, info: SessionInfo | None) -> None:
    state.payg_stops = [stop for stop in state.payg_stops if now - stop[0] < FAILURE_WINDOW_SECONDS]
    if info is not None and info.connection == "payg" and info.engine in state.orchestrator_payg:
        state.payg_stops.append([now, info.engine])


def drop_failing_engine(state: State, now: float) -> bool:
    """数えた停止がすべて同じengineの従量課金によるなら、その従量課金を外して停止を数え直す。

    従量課金の経路の不具合では、休止しても次の起動で同じ接続を選んで止まる（2026-12-14に約1時間のprocess-loopの停止を観測）。
    除外期限が既に過ぎていれば外さず休止させる。サブスクリプションの候補が戻り、従量課金を外しておく期限がないためである。
    pyfltr: allow-comment(判断の理由)
    """
    engines = {engine for _, engine in state.payg_stops}
    if len(engines) != 1 or len(state.payg_stops) != len(state.failures):
        return False
    engine = engines.pop()
    until = state.rejected_engines.get(engine, 0.0)
    if until <= now:
        return False
    state.rejected_payg[engine] = until
    count = len(state.failures)
    state.failures, state.payg_stops, state.limit_stops = [], [], []
    print(
        f"オーケストレーターが{engine}の従量課金の接続で{count}回続けて止まった。"
        f"{clock(until)}まで{engine}の従量課金も外し、残る候補で後任を起動する",
        flush=True,
    )
    return True


def usable(state: State, now: float, model_type: str = "orchestrate") -> list[str]:
    return sorted(
        engine
        for engine, until in state.rejected_engines.items()
        if until > now and state.rejected_payg.get(engine, 0.0) <= now and available(engine, model_type)
    )


def available(engine: str, model_type: str) -> bool:
    try:
        if not payg_launch.available(engine, model_type):
            return False
        return engine != "claude" or model_type != "orchestrate" or supervisor_budget.proposal() is None
    except OSError, ValueError:
        return False
