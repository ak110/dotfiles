import asyncio
import datetime
import subprocess
import time
from collections.abc import Mapping
from typing import Any, Literal, Never, NotRequired, TypedDict

import quart

from agent_toolkit._atk import antigravity_usage, config, config_usage, payg_peers, usage_refresh
from agent_toolkit._atk.serve import read_thread, remote_reads, retained, settings_routes, usage_exchange
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, render_index, safe_base_path
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import payg_budget, process_tree, usage_observation, usage_settings


class _Peer(TypedDict):
    host: str
    used_usd: float
    budget_usd: float | None
    unlimited: bool
    fetched_at: float


class _Budget(payg_budget.DisplayFields, total=False):
    budget_usd: float | None
    unlimited: bool
    used_usd: float
    remaining_usd: float | None
    account: str
    resets_at: str
    peers: list[_Peer]


class _Budgets(TypedDict):
    budgets: dict[str, _Budget]
    budget_observed_at: dict[str, float]
    budget_failures: list[str]


class _LegacyUsage(TypedDict):
    windows: list[dict[str, Any]]
    metadata: dict[str, dict[str, str]]
    accounts: dict[str, dict[str, None]]
    refresh_failures: list[str]
    legacy: bool


class _UsageSample(TypedDict):
    usage: Mapping[str, Any]
    pending: NotRequired[Never]


class _UsageFailure(TypedDict):
    error: str
    usage: NotRequired[Mapping[str, Any]]
    pending: NotRequired[Never]


class _UsagePending(TypedDict):
    pending: Literal[True]
    usage: NotRequired[Never]
    error: NotRequired[Never]


type _RemoteUsage = _UsageSample | _UsageFailure | _UsagePending


class _Antigravity(TypedDict):
    windows: list[dict[str, Any]]
    observed_at: float | None


class _CachedAntigravity(_Antigravity):
    stale: bool


class _LocalUsage(config_usage.UsageDisplay):
    manual: bool


class _Rate(TypedDict):
    rate: dict[str, str | float] | None
    expires: float


def _payg_budgets() -> dict[str, _Budget]:
    budgets: dict[str, _Budget] = {}
    hosts = _payg_remote_hosts() or ()
    for engine in payg_budget.ENGINES:
        try:
            # pyfltr: allow-comment 画面は端末ごとの値を並べてアカウント名で合算するため、自端末分だけを返す。
            budget = config.payg_budget_status(engine, include_usage_when_disabled=True, include_peers=False)
        except OSError, ValueError:
            budgets[engine] = {}
        else:
            display = budget.to_json()
            # pyfltr: allow-comment 取得できない端末の値は、予算判定が保存した最後の値を画面にも示し、判定と同じ合計にする。
            # pyfltr: allow-comment 判定と同じく、現在のremote_hostsに登録した端末の値だけを示す。
            stored = payg_peers.stored_peers(engine, budget.account, display["week_start"]) if budget.account else {}
            stored = {host: peer for host, peer in stored.items() if host in hosts}
            budgets[engine] = {
                "budget_usd": display["budget_usd"],
                "unlimited": display["unlimited"],
                "used_usd": display["used_usd"],
                "remaining_usd": display["remaining_usd"],
                "account": display["account"],
                **payg_budget.display_fields(budget, key_configured=_gemini_key_configured()),
                "resets_at": (budget.week_start + datetime.timedelta(days=7)).isoformat(),
                "peers": [
                    {
                        "host": peer.host,
                        "used_usd": peer.used_usd,
                        "budget_usd": peer.budget_usd,
                        "unlimited": peer.unlimited,
                        "fetched_at": peer.fetched_at,
                    }
                    for peer in stored.values()
                ],
            }
    return budgets


def _gemini_key_configured() -> bool:
    """agyの従量課金用キーが設定されているかを返す。読めない時は使用額0と断定しない。 pyfltr: allow-comment"""
    try:
        return bool(config.resolve_mutable_setting("gemini_payg_api_key"))
    except OSError, ValueError:
        return False


def _payg_remote_hosts() -> tuple[str, ...] | None:
    try:
        return config.parse_remote_hosts(config.resolve_mutable_setting("remote_hosts"))
    except OSError, ValueError:
        return None


def _display_data(refresh: dict[str, Any] | None = None) -> config_usage.UsageDisplay:
    state = usage_settings.read_settings() if refresh is None else refresh
    observed = usage_observation.snapshot(include_history=True)
    result = config_usage.usage_display_snapshot(observed, state)
    now = time.time()
    if "last_refresh_at" in result:
        observed_at = result["last_refresh_at"]
        reuse = (
            isinstance(observed_at, (int, float))
            and not result["refresh_failures"]
            and now - observed_at < usage_refresh.DISPLAY_REFRESH_INTERVAL_SEC
        )
        result["refresh_due"] = not reuse
    return result


def _legacy_usage(snapshot: dict[str, Any]) -> _LegacyUsage | None:
    editor = snapshot.get("reset_editor")
    windows = editor.get("windows") if isinstance(editor, dict) else None
    if not isinstance(editor, dict) or not isinstance(windows, list) or not all(isinstance(row, dict) for row in windows):
        return None
    accounts = editor.get("accounts") if isinstance(editor.get("accounts"), dict) else {}
    names = {"claude": "Claude", "codex": "Codex"}
    return {
        "windows": [{key: window[key] for key in config_usage.USAGE_WINDOW_FIELDS if key in window} for window in windows],
        "metadata": {
            engine: {"contract": plan}
            if isinstance(plan := (accounts.get(engine) or {}).get("plan"), str) and not plan.startswith("unknown")
            else {}
            for engine in names
        },
        "accounts": {engine: {"key": None} for engine in names},
        "refresh_failures": [f"{names[engine]}: 取得失敗" for engine in editor.get("failed_engines") or [] if engine in names],
        "legacy": True,
    }


def _remote_usage(host: str) -> _UsageSample | _UsageFailure:
    try:
        snapshot, _runner = config_access.remote_snapshot(host, read_only=True, observe_usage=True)
    except config_access.ReadOnlyUnsupported:
        return {"error": "SSH先のatkを更新してください"}
    except (ValueError, TypeError, OSError, subprocess.TimeoutExpired, WebInputError) as error:
        return {"error": settings_routes._read_failure_reason(error)}
    display = snapshot.get("usage_display")
    usage = display if isinstance(display, dict) and isinstance(display.get("windows"), list) else _legacy_usage(snapshot)
    if usage is None:
        return {"error": "SSH先のatkを更新してください"}
    return {"usage": usage}


def register_usage_routes(app: quart.Quart) -> None:
    store = retained.for_app(app)
    interval = usage_refresh.DISPLAY_REFRESH_INTERVAL_SEC
    agy_reclaim: process_tree.ReclaimError | None = None
    manual = False
    refreshing = False
    agy_refreshing = False

    async def refresh_antigravity(_host: str) -> _Antigravity:
        nonlocal agy_refreshing
        try:
            return await read_antigravity(_host)
        finally:
            agy_refreshing = False

    async def read_antigravity(_host: str) -> _Antigravity:
        nonlocal agy_reclaim
        if agy_reclaim is not None:
            if await remote_reads.run(app, agy_reclaim.retry):
                raise OSError("前回の取得処理を終了しています")
            agy_reclaim = None
        try:
            windows = await remote_reads.run(app, antigravity_usage.read_antigravity_usage)
        except process_tree.ReclaimError as error:
            agy_reclaim = error
            raise
        return {"windows": windows, "observed_at": time.time() if windows else None}

    async def refresh_remote_usage(host: str) -> _RemoteUsage:
        result = await remote_reads.run(app, _remote_usage, host)
        if "error" in result:
            raise OSError(result["error"])
        return result

    async def refresh_local(_host: str) -> _LocalUsage:
        nonlocal manual, refreshing
        force, manual = manual, False
        try:
            state = await remote_reads.run(app, usage_refresh.refresh_for_display, force=force)
            if state.get("refresh_failures") and not force:
                await asyncio.sleep(1.5)
                state = await remote_reads.run(app, usage_refresh.refresh_for_display, force=False)
            return {**await read_thread.run(_display_data, state), "manual": force}
        finally:
            if force:
                refreshing = False

    async def refresh_budget(_host: str) -> _Budgets:
        now = time.time()
        current = await read_thread.run(_payg_budgets)
        last = store.get("budget").value or {}
        snapshots = dict(last.get("budgets", {}))
        observed = dict(last.get("budget_observed_at", {}))
        for engine in payg_budget.ENGINES:
            if current.get(engine):
                snapshots[engine] = current[engine]
                observed[engine] = now
            elif observed.get(engine, 0) < payg_budget.week_start_jst().timestamp():
                snapshots.pop(engine, None)
                observed.pop(engine, None)
        return {
            "budgets": snapshots,
            "budget_observed_at": observed,
            "budget_failures": [engine for engine in payg_budget.ENGINES if not current.get(engine)],
        }

    async def refresh_rate(_host: str) -> _Rate:
        rate = await read_thread.run(usage_exchange.fetch_daily_rate)
        return {"rate": rate, "expires": time.monotonic() + (1800 if rate else 300)}

    store.register("usage", refresh_remote_usage, interval, lambda: _payg_remote_hosts() or ())
    store.register("local-usage", refresh_local, interval)
    store.register("antigravity", refresh_antigravity, interval)
    store.register("budget", refresh_budget, interval)
    store.register("rate", refresh_rate, 1800)

    def cached_remote(host: str) -> _RemoteUsage:
        sample = store.get("usage", host)
        if sample.error:
            return {**(sample.value or {}), "error": str(sample.error)}
        if not sample.value:
            return {"pending": True}
        return {**sample.value, "usage": sample.value["usage"]}

    def cached_antigravity() -> _CachedAntigravity:
        sample = store.get("antigravity")
        return {"windows": [], "observed_at": None, **(sample.value or {}), "stale": sample.error is not None}

    @app.post("/api/usage/remote")
    async def usage_remote() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        host = payload.get("host") if isinstance(payload, dict) else None
        if not isinstance(host, str) or not host or not isinstance(payload.get("force"), bool):
            raise WebInputError("取得するホストを指定してください", next_action="利用枠画面を開き直して再取得する")
        hosts = await read_thread.run(_payg_remote_hosts)
        if hosts is None or host not in hosts:
            raise WebInputError(
                "remote_hostsに登録したホストを指定してください", next_action="設定画面でremote_hostsを確認する"
            )
        if payload["force"]:
            store.request("usage", host)
        return json_no_store({"host": host, **cached_remote(host)})

    @app.get("/usage")
    async def usage_index() -> quart.Response:
        return no_store(
            render_index(app.config["PLANS_CONTEXT"], safe_base_path(quart.request.root_path), "usage"),
            "text/html; charset=utf-8",
        )

    @app.get("/api/usage")
    async def usage_view() -> quart.Response:
        local = store.get("local-usage")
        display = dict(local.value or await read_thread.run(_display_data))
        display["refreshing"] = refreshing
        display["antigravity_refreshing"] = agy_refreshing
        if local.error:
            display["refresh_failures"] = ["利用枠を取得できません。"]
        hosts = await read_thread.run(_payg_remote_hosts)
        display["payg_remote_hosts"] = hosts
        display["remote_usage"] = {host: cached_remote(host) for host in hosts or ()}
        display["antigravity"] = cached_antigravity()
        remote_budgets = {}
        week = payg_budget.week_start_jst()
        for host in hosts or ():
            entry = store.get("settings", host)
            settings = entry.value or {}
            remote_budgets[host] = {
                "week_start": week.isoformat(),
                "payg_budget": settings.get("payg_budget", {}),
                "fetched_at": settings.get("fetched_at"),
                "pending": entry.value is None
                and entry.failures < 3
                and not isinstance(entry.error, config_access.ReadOnlyUnsupported),
                "legacy": isinstance(entry.shown_error, config_access.ReadOnlyUnsupported),
                "error": settings_routes._read_failure_reason(entry.shown_error) if entry.shown_error else None,
            }
        display["remote_budgets"] = remote_budgets
        snapshot = dict(store.get("budget").value or {})
        week_start = week.timestamp()
        if snapshot.get("budget_observed_at") and all(at < week_start for at in snapshot["budget_observed_at"].values()):
            snapshot.pop("budgets", None)
        rate = store.get("rate").value or {}
        ttl = rate.get("expires", 0) - time.monotonic()
        if rate.get("rate") and ttl > 0:
            snapshot.update(rate=rate["rate"], rate_ttl=ttl)
        if snapshot:
            display["payg_snapshot"] = snapshot
        return json_no_store(display)

    @app.get("/api/usage/payg-budget")
    async def usage_payg_budget() -> quart.Response:
        return json_no_store((store.get("budget").value or {}).get("budgets", {}))

    @app.get("/api/usage/payg-hosts")
    async def usage_payg_hosts() -> quart.Response:
        return json_no_store({"hosts": await read_thread.run(_payg_remote_hosts)})

    @app.get("/api/usage/exchange-rate")
    async def usage_exchange_rate() -> quart.Response:
        cached = store.get("rate").value or {}
        response = json_no_store({"rate": cached.get("rate")})
        if cached.get("rate"):
            response.headers["X-Atk-Rate-Ttl"] = str(max(0.0, cached["expires"] - time.monotonic()))
        return response

    @app.post("/api/usage/antigravity")
    async def usage_antigravity() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("force"), bool):
            raise WebInputError("取得方法を指定してください", next_action="利用枠画面を開き直して再取得する")
        if payload["force"]:
            store.request("antigravity")
        return json_no_store(cached_antigravity())

    @app.post("/api/usage/refresh")
    async def usage_refresh_request() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("force"), bool):
            raise WebInputError("取得方法を指定してください", next_action="利用枠画面を開き直して再取得する")
        nonlocal manual, refreshing, agy_refreshing
        if payload["force"] and not refreshing:
            manual = refreshing = agy_refreshing = True
            await store.configure()
            for source in ("local-usage", "usage", "budget", "antigravity", "settings", "rate"):
                store.request(source)
        return await usage_view()
