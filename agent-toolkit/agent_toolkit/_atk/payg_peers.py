"""同じ従量課金のアカウント名を設定した他端末の、今週の自端末分の使用額と週次上限を集める。

他端末の値は、利用枠の画面が端末ごとの値を読むのと同じ`atk config snapshot --read-only`をSSHで実行して得る。
接続先の値は接続先自身の使用額だけを使い、接続先が合算した値は使わない。合算を重ねて数えないためである。
取得に成功した値は取得時刻とともに状態ディレクトリへ保存し、取得できない間は最後に取得できた値で合算する。
使用額の算出と同じ間隔（`payg_budget.SPEND_CACHE_SECONDS`）で結果を再利用し、判定のたびにSSHを繰り返さない。
pyfltr: allow-comment
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import dataclasses
import json
import math
import pathlib
import sqlite3
import threading
import time
from typing import Any

from agent_toolkit._common import payg_budget, state_paths, usage_observation
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.rejection import Check

_cache: dict[tuple[str, str, str, tuple[str, ...]], tuple[float, list[payg_budget.PeerUsage], tuple[str, ...]]] = {}
_cache_lock = threading.Lock()


def store_path() -> pathlib.Path:
    return state_paths.state_dir() / "payg-peers.json"


def _read_store() -> dict[str, Any] | None:
    try:
        value = json.loads(store_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def stored_peers(engine: str, account: str, week_start: str) -> dict[str, payg_budget.PeerUsage]:
    """最後に取得できた同じアカウント名の端末の値を、今週分だけ返す。 pyfltr: allow-comment"""
    accounts = (_read_store() or {}).get(engine)
    entries = accounts.get(account) if isinstance(accounts, dict) else None
    peers: dict[str, payg_budget.PeerUsage] = {}
    if not isinstance(entries, dict):
        return peers
    for host, entry in entries.items():
        if not isinstance(entry, dict) or entry.get("week_start") != week_start:
            continue
        used, budget, fetched_at = entry.get("used_usd"), entry.get("budget_usd"), entry.get("fetched_at")
        if not isinstance(used, (int, float)) or not isinstance(fetched_at, (int, float)):
            continue
        peers[host] = payg_budget.PeerUsage(
            host=host,
            used_usd=float(used),
            budget_usd=float(budget) if isinstance(budget, (int, float)) else None,
            unlimited=entry.get("unlimited") is True,
            fetched_at=float(fetched_at),
            stale=True,
        )
    return peers


def _observed_at(entry: object) -> float:
    if not isinstance(entry, dict):
        return -math.inf
    times = [value for key in ("fetched_at", "left_at") if isinstance(value := entry.get(key), (int, float))]
    return max(times, default=-math.inf)


def _shared_before(entry: object) -> bool:
    return isinstance(entry, dict) and ("fetched_at" in entry or entry.get("was_shared") is True)


def _remember(engine: str, account: str, hosts: tuple[str, ...]) -> set[str]:
    with usage_observation.allocation_database(store_path().parent, write=bool(hosts)) as db:
        if db is None:
            return set()
        if hosts:
            db.execute(
                "CREATE TABLE IF NOT EXISTS payg_members(engine TEXT,account TEXT,host TEXT,PRIMARY KEY(engine,account,host))"
            )
            db.executemany("INSERT OR IGNORE INTO payg_members VALUES(?,?,?)", [(engine, account, host) for host in hosts])
        elif not db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_members'").fetchone():
            return set()
        return {row[0] for row in db.execute("SELECT host FROM payg_members WHERE engine=? AND account=?", (engine, account))}


def _save(
    engine: str,
    account: str,
    week_start: str,
    fetched: list[payg_budget.PeerUsage],
    left: tuple[tuple[str, float], ...],
) -> None:
    """取得できた値を保存し、別のアカウント名へ移った端末の値を移った記録へ置き換える。

    並行する照会は取得の順と保存の順が逆になり得るため、保存済みの記録より新しい観測だけを書く。
    移った記録（`left_at`）も観測時刻を持ち、それより古い取得で値を戻さない。
    pyfltr: allow-comment
    """
    if not fetched and not left:
        return
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            state = _read_store()
            if fetched:
                _remember(engine, account, tuple(peer.host for peer in fetched))
            if state is None:
                return
            accounts = state.setdefault(engine, {})
            if not isinstance(accounts, dict):
                return
            entries = accounts.setdefault(account, {})
            if not isinstance(entries, dict):
                return
            changed = False
            for host, observed_at in left:
                if _observed_at(entries.get(host)) < observed_at:
                    old = entries.get(host, {})
                    entries[host] = {"left_at": observed_at, "week_start": week_start, "was_shared": _shared_before(old)}
                    changed = True
            for peer in fetched:
                if _observed_at(entries.get(peer.host)) < peer.fetched_at:
                    entries[peer.host] = {
                        "used_usd": peer.used_usd,
                        "budget_usd": peer.budget_usd,
                        "unlimited": peer.unlimited,
                        "week_start": week_start,
                        "fetched_at": peer.fetched_at,
                    }
                    changed = True
            if changed:
                atomic_write(path, json.dumps(state, ensure_ascii=False, allow_nan=False) + "\n")
        finally:
            release_lock(lock)


def _peer_usage(host: str, engine: str, account: str, week_start: str) -> payg_budget.PeerUsage | float:
    """同じアカウント名の端末の値を返す。別のアカウント名の端末は、その観測時刻を返す。 pyfltr: allow-comment"""
    # pyfltr: allow-comment SSHとWebの依存を持つ設定画面の取得処理は設定の解決から循環して読み込まれるため、使うときに読み込む。
    from agent_toolkit._atk.serve import settings_routes  # noqa: PLC0415

    snapshot, _runner = settings_routes._remote_snapshot(host, read_only=True)
    budgets = snapshot.get("payg_budget")
    budget: Any = budgets.get(engine) if isinstance(budgets, dict) else None
    if not isinstance(budget, dict) or not isinstance(budget.get("account"), str):
        raise ValueError(Check.AUTHORITY.explain(f"{host}の財布の名前を確認できない"))
    if budget["account"] != account:
        return time.time()
    if budget.get("week_start") != week_start:
        raise ValueError(Check.AUTHORITY.explain(f"{host}の集計週が一致しない"))
    used = budget.get("own_used_usd", budget.get("used_usd"))
    limit = budget.get("budget_usd")
    unlimited = budget.get("unlimited") is True
    if not isinstance(used, (int, float)) or (not unlimited and not isinstance(limit, (int, float))):
        raise ValueError(Check.AUTHORITY.explain(f"{host}の使用額か週次上限を解釈できない"))
    return payg_budget.PeerUsage(
        host=host,
        used_usd=float(used),
        budget_usd=None if unlimited else float(limit),
        unlimited=unlimited,
        fetched_at=time.time(),
        wallet_protocol=snapshot.get("payg_protocol") == 1,
    )


def peer_usage(
    engine: str, account: str, week_start: str, hosts: tuple[str, ...], *, refresh: bool = False
) -> tuple[list[payg_budget.PeerUsage], tuple[str, ...]]:
    """同じアカウント名の端末の値と、一度も取得できていない端末を返す。

    今回取得できなかった端末は、保存済みの今週の値があれば`stale`の値として返す。
    pyfltr: allow-comment
    """
    key = (engine, account, week_start, hosts)
    current = time.monotonic()
    with _cache_lock:
        cached = _cache.get(key)
        if not refresh and cached is not None and current - cached[0] < payg_budget.SPEND_CACHE_SECONDS:
            return cached[1], cached[2]
    fetched: list[payg_budget.PeerUsage] = []
    left: list[tuple[str, float]] = []
    failures: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        # `atk serve`の集約したSSH接続はアプリの文脈から選ぶ。  # pyfltr: allow-comment
        # 文脈を引き継がないと、取得のたびに新しいSSH接続を作る。  # pyfltr: allow-comment
        futures = {
            host: pool.submit(contextvars.copy_context().run, _peer_usage, host, engine, account, week_start) for host in hosts
        }
        for host, future in futures.items():
            try:
                peer = future.result()
            except Exception:  # noqa: BLE001  # 失敗したホストを集めて報告する
                failures.append(host)
            else:
                if isinstance(peer, payg_budget.PeerUsage):
                    fetched.append(peer)
                else:
                    left.append((host, peer))
    # pyfltr: allow-comment 保存できなくても今回取得できた値で判定できるため、判定は止めない。次の取得で保存し直す。
    with contextlib.suppress(OSError, ValueError, sqlite3.Error):
        _save(engine, account, week_start, fetched, tuple(left))
    stored = stored_peers(engine, account, week_start) if failures else {}
    peers = [*fetched, *(stored[host] for host in failures if host in stored)]
    missing = tuple(host for host in failures if host not in stored)
    with _cache_lock:
        _cache[key] = (current, peers, missing)
    return peers, missing


def shared_status(
    status: payg_budget.PaygBudgetStatus, hosts: tuple[str, ...], *, refresh: bool = False
) -> payg_budget.PaygBudgetStatus:
    """アカウント名を設定した判定へ、同じ名前の端末の使用額と週次上限を合わせる。 pyfltr: allow-comment"""
    if not status.account or status.budget_usd == 0.0:
        return status
    peers = []
    if hosts:
        peers, missing = peer_usage(status.engine, status.account, status.week_start.isoformat(), hosts, refresh=refresh)
        status = payg_budget.with_peers(status, peers, missing)
    stored = _read_store()
    accounts = (stored or {}).get(status.engine, {})
    entries = accounts.get(status.account, {}) if isinstance(accounts, dict) else None
    if not isinstance(entries, dict):
        return dataclasses.replace(status, shared_unresolved=True)
    observed = tuple(host for host, entry in entries.items() if _shared_before(entry))
    try:
        if stored is None:
            with usage_observation.allocation_database(store_path().parent, write=False) as db:
                if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_members'").fetchone():
                    return dataclasses.replace(status, shared_unresolved=True)
        known = _remember(status.engine, status.account, ())
        if set(observed) - known:
            known = _remember(status.engine, status.account, observed)
    except OSError, ValueError, sqlite3.Error:
        return dataclasses.replace(status, shared_unresolved=True)
    if (
        stored is not None
        and known
        and known == set(status.shared_hosts)
        and not status.missing_hosts
        and not status.stale_hosts
        and all(peer.wallet_protocol for peer in peers)
    ):
        return dataclasses.replace(status, wallet_protocol=True)
    if known:
        return dataclasses.replace(status, shared_unresolved=True)
    return status
