"""接続先の値は接続先自身の使用額だけを使い、接続先が合算した値は使わない。
合算を重ねて数えないためである。 pyfltr: allow-comment(判断の理由)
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
import subprocess
import threading
import time
from collections.abc import Mapping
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


def _members(db: sqlite3.Connection, engine: str, account: str) -> set[str]:
    return {row[0] for row in db.execute("SELECT host FROM payg_members WHERE engine=? AND account=?", (engine, account))}


def _remember(db: sqlite3.Connection, engine: str, account: str, hosts: set[str]) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS payg_members(engine TEXT,account TEXT,host TEXT,PRIMARY KEY(engine,account,host))")
    db.executemany("INSERT OR IGNORE INTO payg_members VALUES(?,?,?)", [(engine, account, host) for host in hosts])


def _required_hosts(engine: str, account: str, *, migrate: bool) -> set[str] | None:
    try:
        stored = _read_store()
        accounts = (stored or {}).get(engine, {})
        entries = accounts.get(account, {}) if isinstance(accounts, dict) else None
        if not isinstance(entries, dict):
            return None
        observed = {host for host, entry in entries.items() if _shared_before(entry)}
        with usage_observation.allocation_database(store_path().parent, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_members'").fetchone():
                if stored is None:
                    return None
                known = set()
            else:
                known = _members(db, engine, account)
        if migrate and observed - known:
            _save(engine, account, payg_budget.week_start_jst().isoformat(), [], ())
        return known | observed if stored is not None or not known else None
    except OSError, ValueError, sqlite3.Error:
        return None


def _pending(db: sqlite3.Connection, engine: str, account: str, week: str) -> set[str]:
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_departures'").fetchone():
        return set()
    return {
        row[0]
        for row in db.execute(
            "SELECT host FROM payg_departures WHERE engine=? AND account=? AND first_week<?", (engine, account, week)
        )
    }


def _confirm_departures(engine: str, account: str, week: str, left: tuple[tuple[str, float], ...]) -> set[str]:
    if not left:
        return set()
    with usage_observation.allocation_database(store_path().parent, write=False) as db:
        pending = _pending(db, engine, account, week) if db is not None else set()
    from agent_toolkit._atk.ssh import config_access  # noqa: PLC0415

    confirmed = set()
    for host, _ in left:
        if host in pending:
            try:
                reply = config_access.wallet_rpc(host, {"op": "departure", "engine": engine, "account": account, "week": week})
            except OSError, ValueError, subprocess.SubprocessError:
                continue
            if (
                reply.get("clear") is True
                and reply.get("week") == week
                and reply.get("host") == host.rsplit("@", 1)[-1].casefold()
            ):
                confirmed.add(host)
    return confirmed


def _record_members(
    engine: str,
    account: str,
    week_start: str,
    fetched: list[payg_budget.PeerUsage],
    left: tuple[tuple[str, float], ...],
    entries: object,
) -> tuple[set[str], set[str]]:
    shared = {peer.host for peer in fetched}
    if isinstance(entries, dict):
        shared.update(host for host, entry in entries.items() if _shared_before(entry))
    with usage_observation.allocation_database(store_path().parent, write=True) as db:
        assert db is not None
        _remember(db, engine, account, shared)
        db.execute(
            "CREATE TABLE IF NOT EXISTS payg_departures(engine TEXT,account TEXT,host TEXT,first_week TEXT,"
            "PRIMARY KEY(engine,account,host))"
        )
        db.executemany(
            "DELETE FROM payg_departures WHERE engine=? AND account=? AND host=?",
            [(engine, account, peer.host) for peer in fetched],
        )
        if not isinstance(entries, dict):
            return set(), set()
        known = _members(db, engine, account)
        db.executemany(
            "INSERT OR IGNORE INTO payg_departures VALUES(?,?,?,?)",
            [
                (engine, account, host, week_start)
                for host, at in left
                if host in known and _observed_at(entries.get(host)) < at
            ],
        )
        return known, _pending(db, engine, account, week_start)


def _save(
    engine: str,
    account: str,
    week_start: str,
    fetched: list[payg_budget.PeerUsage],
    left: tuple[tuple[str, float], ...],
) -> None:
    confirmed = _confirm_departures(engine, account, week_start, left)
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            state = _read_store()
            accounts = state.setdefault(engine, {}) if state is not None else None
            entries = accounts.setdefault(account, {}) if isinstance(accounts, dict) else None
            known, pending = _record_members(engine, account, week_start, fetched, left, entries)
            if not isinstance(entries, dict):
                return
            confirmed &= pending
            changed = False
            retired = []
            for host, observed_at in left:
                if _observed_at(entries.get(host)) < observed_at:
                    if host in confirmed:
                        retired.append((engine, account, host))
                    entries[host] = {
                        "left_at": observed_at,
                        "week_start": week_start,
                        "was_shared": host in known and host not in confirmed,
                    }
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
            if retired:
                with usage_observation.allocation_database(path.parent, write=True) as db:
                    assert db is not None
                    if (
                        db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_claim'").fetchone()
                        and db.execute(
                            "SELECT 1 FROM payg_claim WHERE engine=? AND expires>?", (engine, time.time())
                        ).fetchone()
                    ):
                        return
                    db.executemany("DELETE FROM payg_members WHERE engine=? AND account=? AND host=?", retired)
                    db.executemany("DELETE FROM payg_departures WHERE engine=? AND account=? AND host=?", retired)
        finally:
            release_lock(lock)


def _peer_usage(host: str, engine: str, account: str, week_start: str) -> payg_budget.PeerUsage | float:
    # SSH先の設定の取得処理は設定の解決から循環して読み込まれるため、使うときに読み込む。
    # pyfltr: allow-comment(判断の理由)
    from agent_toolkit._atk.ssh import config_access  # noqa: PLC0415

    observed_at = time.time()
    snapshot, _runner = config_access.remote_snapshot(host, read_only=True)
    return _parse_peer(host, engine, account, week_start, snapshot, observed_at)


def _parse_peer(
    host: str, engine: str, account: str, week_start: str, snapshot: Mapping[str, Any], observed_at: float
) -> payg_budget.PeerUsage | float:
    budgets = snapshot.get("payg_budget")
    budget: Any = budgets.get(engine) if isinstance(budgets, dict) else None
    if not isinstance(budget, dict) or not isinstance(budget.get("account"), str):
        raise ValueError(Check.AUTHORITY.explain(f"{host}の財布の名前を確認できない"))
    if budget["account"] != account:
        return observed_at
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
        reserved_usd=float(reserved.get(engine, 0.0)) if isinstance(reserved := snapshot.get("payg_reserved"), dict) else 0.0,
        wallet_protocol=snapshot.get("payg_protocol") == payg_budget.WALLET_PROTOCOL,
    )


def peer_usage(
    engine: str, account: str, week_start: str, hosts: tuple[str, ...], *, refresh: bool = False
) -> tuple[list[payg_budget.PeerUsage], tuple[str, ...]]:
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
        # 文脈を引き継がないと、取得のたびに新しいSSH接続を作る。 pyfltr: allow-comment(判断の理由)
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
    if fetched or left:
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
    if not status.account or status.budget_usd == 0.0:
        return status
    peers = []
    if hosts:
        peers, missing = peer_usage(status.engine, status.account, status.week_start.isoformat(), hosts, refresh=refresh)
        status = payg_budget.with_peers(status, peers, missing)
    known = _required_hosts(status.engine, status.account, migrate=True)
    if (
        known
        and known == set(status.shared_hosts)
        and not status.missing_hosts
        and not status.stale_hosts
        and all(peer.wallet_protocol for peer in peers)
    ):
        return dataclasses.replace(status, wallet_protocol=True)
    if known is None or known or peers:
        return dataclasses.replace(status, shared_unresolved=True)
    return status


SHARING_REASON = "共有財布の参加端末を確認できないため、従量課金を使えません。"


def for_display(status: payg_budget.PaygBudgetStatus) -> payg_budget.PaygBudgetStatus:
    if status.requires_shared_authority and not status.wallet_protocol:
        return dataclasses.replace(status, allowed=False, reason=status.reason + SHARING_REASON)
    return status


def cached_unresolved(engine: str, account: str, snapshots: Mapping[str, Mapping[str, Any] | None]) -> bool:
    known = _required_hosts(engine, account, migrate=False)
    if known is None or known - snapshots.keys():
        return True
    for host, snapshot in snapshots.items():
        if snapshot is None:
            continue
        try:
            peer = _parse_peer(host, engine, account, payg_budget.week_start_jst().isoformat(), snapshot, time.time())
        except ValueError, TypeError:
            return True
        if isinstance(peer, payg_budget.PeerUsage):
            if not peer.wallet_protocol:
                return True
        elif host in known:
            return True
    return False
