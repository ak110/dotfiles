"""利用上限で拒否されたengineを、従量課金の接続だけで後任の候補に残す判定。  pyfltr: allow-comment

利用上限はサブスクリプションの接続に作用し、従量課金の接続には及ばない。engineごと外すと、週予算が残っていても
サブスクリプションの解除まで（週次なら数日）後任を起動できない（2026-12-10に観測）。
"""

from __future__ import annotations

from collections.abc import Iterable

from agent_toolkit._atk import payg_launch
from agent_toolkit._atk.loop import supervisor_budget
from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import FAILURE_WINDOW_SECONDS, SessionInfo, State
from agent_toolkit._common import quota_failure

CHECK_SECONDS = 300
"""起動を待つ間に従量課金の可否を確かめ直す間隔。週の使用額の集計はセッション記録を読むため、点検のたびには行わない。

pyfltr: allow-comment
"""


def record_failure(state: State, quota: quota_failure.Failure, until: float) -> None:
    """従量課金の接続も拒否されたか、どの接続が拒否されたか分からない失敗なら、従量課金も期限まで外す。

    Claudeは全接続の不成立に接続ごとの内訳を付けるため、内訳に従量課金がなければ従量課金は拒否されていない。
    他のengineの失敗は内訳を持たない。  pyfltr: allow-comment
    """
    if quota.engine is not None and (quota.engine != "claude" or "payg" in quota.connections):
        state.rejected_payg[quota.engine] = until


def record_launch(state: State, engines: Iterable[str], until: float) -> None:
    """従量課金も試して起動できなかったengineを、期限まで従量課金の候補からも外す。  pyfltr: allow-comment"""
    for engine in engines:
        state.rejected_payg[engine] = until


def record_request(state: State, engines: Iterable[str]) -> None:
    """起動の要求へ従量課金だけで試すよう渡したengineを、起動した会話の停止の判定のために残す。  pyfltr: allow-comment"""
    given = sorted(engines)
    previous = state.launch_payg
    if previous is not None and previous["attempt"] == state.launch_attempt:
        given = [engine for engine in given if engine in previous["engines"]]
    state.launch_payg = {"attempt": state.launch_attempt, "engines": given}


def record_stop(state: State, now: float, info: SessionInfo | None) -> None:
    """数えた停止のうち、従量課金だけで試したengineの従量課金の接続で動いた会話のものを残す。  pyfltr: allow-comment

    指定せずに従量課金が選ばれた会話は、従量課金を外しても次の起動の候補が変わらないため含めない。
    """
    state.payg_stops = [stop for stop in state.payg_stops if now - stop[0] < FAILURE_WINDOW_SECONDS]
    if info is not None and info.connection == "payg" and info.engine in state.orchestrator_payg:
        state.payg_stops.append([now, info.engine])


def drop_failing_engine(state: State, now: float) -> bool:
    """数えた停止がすべて同じengineの従量課金によるなら、その従量課金を外して停止を数え直す。  pyfltr: allow-comment

    従量課金の経路の不具合では、休止しても次の起動で同じ接続を選んで止まる（2026-12-14に約1時間の巡回の停止を観測）。
    除外期限が既に過ぎていれば外さず休止させる。サブスクリプションの候補が戻り、従量課金を外しておく期限がないためである。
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
    """外しているengineのうち、従量課金の接続で`model_type`の担当を起動できるもの。

    接続の候補は役割ごとに違いうるため、監査役は自身の役割文書の`model_type`で判定する。  pyfltr: allow-comment
    """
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
