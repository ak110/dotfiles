"""同じ従量課金のアカウント名を設定した他端末の、今週の自端末分の使用額を集める。

他端末の使用額は、利用枠の画面が端末ごとの値を読むのと同じ`atk config snapshot --read-only`をSSHで実行して得る。
接続先の値は接続先自身の使用額だけを使い、接続先が合算した値は使わない。合算を重ねて数えないためである。
使用額の算出と同じ間隔（`payg_budget.SPEND_CACHE_SECONDS`）で結果を再利用し、判定のたびにSSHを繰り返さない。
pyfltr: allow-comment
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from typing import Any

from agent_toolkit._common import payg_budget

_cache: dict[tuple[str, str, str, tuple[str, ...]], tuple[float, dict[str, float], tuple[str, ...]]] = {}
_cache_lock = threading.Lock()


def _peer_usage(host: str, engine: str, account: str, week_start: str) -> float | None:
    # pyfltr: allow-comment SSHとWebの依存を持つ設定画面の取得処理は設定の解決から循環して読み込まれるため、使う時に読み込む。
    from agent_toolkit._atk.serve import settings_routes  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    snapshot, _runner = settings_routes._remote_snapshot(host, read_only=True)  # pylint: disable=protected-access
    budgets = snapshot.get("payg_budget")
    budget: Any = budgets.get(engine) if isinstance(budgets, dict) else None
    if not isinstance(budget, dict) or budget.get("account") != account:
        return None
    if budget.get("week_start") != week_start:
        raise ValueError(f"{host}の集計週が一致しない")
    used = budget.get("own_used_usd", budget.get("used_usd"))
    if not isinstance(used, (int, float)):
        raise ValueError(f"{host}の使用額を解釈できない")
    return float(used)


def peer_usage(engine: str, account: str, week_start: str, hosts: tuple[str, ...]) -> tuple[dict[str, float], tuple[str, ...]]:
    """同じアカウント名の端末ごとの使用額と、使用額を確かめられなかった端末を返す。 pyfltr: allow-comment"""
    key = (engine, account, week_start, hosts)
    current = time.monotonic()
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and current - cached[0] < payg_budget.SPEND_CACHE_SECONDS:
            return cached[1], cached[2]
    peers: dict[str, float] = {}
    failures: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        futures = {host: pool.submit(_peer_usage, host, engine, account, week_start) for host in hosts}
        for host, future in futures.items():
            try:
                used = future.result()
            except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                failures.append(host)
            else:
                if used is not None:
                    peers[host] = used
    with _cache_lock:
        _cache[key] = (current, peers, tuple(failures))
    return peers, tuple(failures)


def shared_status(status: payg_budget.PaygBudgetStatus, hosts: tuple[str, ...]) -> payg_budget.PaygBudgetStatus:
    """アカウント名を設定した判定へ、同じ名前の端末の使用額を合算する。 pyfltr: allow-comment"""
    if not status.account or not hosts or status.unlimited or status.budget_usd == 0.0:
        return status
    peers, failures = peer_usage(status.engine, status.account, status.week_start.isoformat(), hosts)
    return payg_budget.with_peers(status, peers, failures)
