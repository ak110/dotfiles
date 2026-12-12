"""利用上限で拒否されたengineを、従量課金の接続だけで後任の候補に残す判定。  pyfltr: allow-comment

利用上限はサブスクリプションの接続に作用し、従量課金の接続には及ばない。engineごと外すと、週予算が残っていても
サブスクリプションの解除まで（週次なら数日）後任を起動できない（2026-12-10に観測）。
"""

from __future__ import annotations

from collections.abc import Iterable

from agent_toolkit._atk import payg_launch
from agent_toolkit._atk.loop.supervisor_records import State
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


def usable(state: State, now: float, model_type: str = "orchestrate") -> list[str]:
    """外しているengineのうち、従量課金の接続で`model_type`の担当を起動できるもの。

    接続の候補は役割ごとに違いうるため、監査役は自身の役割文書の`model_type`で判定する。  pyfltr: allow-comment
    """
    return sorted(
        engine
        for engine, until in state.rejected_engines.items()
        if until > now and state.rejected_payg.get(engine, 0.0) <= now and _available(engine, model_type)
    )


def _available(engine: str, model_type: str) -> bool:
    try:
        return payg_launch.available(engine, model_type)
    except OSError, ValueError:
        return False
