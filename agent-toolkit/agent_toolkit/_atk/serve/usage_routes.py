import asyncio
import datetime
import subprocess
import time
from typing import Any

import quart

from agent_toolkit._atk import config, config_screen, config_usage, payg_peers, usage_refresh
from agent_toolkit._atk.serve import remote_reads, retained, settings_routes, usage_exchange
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, render_index, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import claude_quota_guard, payg_budget, process_tree, usage_observation, usage_settings


def _claude_quota_guard(now: float) -> dict[str, Any]:
    reserve = config.limit_policy("claude").reserve_percent
    return claude_quota_guard.status(enabled=reserve is not None, threshold=100.0 - (reserve or 0), now=now)


def _payg_budgets() -> dict[str, dict[str, Any]]:
    budgets: dict[str, dict[str, Any]] = {}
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
                **{key: display[key] for key in ("budget_usd", "unlimited", "used_usd", "remaining_usd", "account")},
                **({"reason": budget.reason} if budget.reason else {}),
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


def _payg_remote_hosts() -> tuple[str, ...] | None:
    try:
        return config.parse_remote_hosts(config.resolve_mutable_setting("remote_hosts"))
    except OSError, ValueError:
        return None


def _display_data(refresh: dict[str, Any] | None = None) -> dict[str, Any]:
    state = usage_settings.read_settings() if refresh is None else refresh
    observed = usage_observation.snapshot(include_history=True)
    result = config_usage.usage_display_snapshot(observed, state)
    now = time.time()
    result.update(claude_quota_guard=_claude_quota_guard(now))
    if "last_refresh_at" in result:
        observed_at = result["last_refresh_at"]
        reuse = (
            isinstance(observed_at, (int, float))
            and not result["refresh_failures"]
            and now - observed_at < usage_refresh.DISPLAY_REFRESH_INTERVAL_SEC
        )
        result["refresh_due"] = not reuse
    return result


def _legacy_usage(snapshot: dict[str, Any]) -> dict[str, Any] | None:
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


def _remote_usage(host: str) -> dict[str, Any]:
    try:
        snapshot, _runner = settings_routes._remote_snapshot(host, read_only=True, observe_usage=True)
    except settings_routes._ReadOnlyUnsupported:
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

    async def refresh_antigravity(_host: str) -> dict[str, Any]:
        nonlocal agy_refreshing
        try:
            return await read_antigravity(_host)
        finally:
            agy_refreshing = False

    async def read_antigravity(_host: str) -> dict[str, Any]:
        nonlocal agy_reclaim
        if agy_reclaim is not None:
            if await asyncio.to_thread(agy_reclaim.retry):
                raise OSError("前回の取得処理を終了しています")
            agy_reclaim = None
        try:
            windows = await asyncio.to_thread(usage_refresh.read_antigravity_usage)
        except process_tree.ReclaimError as error:
            agy_reclaim = error
            raise
        return {"windows": windows, "observed_at": time.time() if windows else None}

    async def refresh_remote_usage(host: str) -> dict[str, Any]:
        result = await remote_reads.run(app, _remote_usage, host)
        if "error" in result:
            raise OSError(result["error"])
        return result

    async def refresh_local(_host: str) -> dict[str, Any]:
        nonlocal manual, refreshing
        force, manual = manual, False
        try:
            state = await asyncio.to_thread(usage_refresh.refresh_for_display, force=force)
            if state.get("refresh_failures") and not force:
                await asyncio.sleep(1.5)
                state = await asyncio.to_thread(usage_refresh.refresh_for_display, force=False)
            return {**await asyncio.to_thread(_display_data, state), "manual": force}
        finally:
            if force:
                refreshing = False

    async def refresh_budget(_host: str) -> dict[str, Any]:
        now = time.time()
        current = await asyncio.to_thread(_payg_budgets)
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

    async def refresh_rate(_host: str) -> dict[str, Any]:
        rate = await asyncio.to_thread(usage_exchange.fetch_daily_rate)
        return {"rate": rate, "expires": time.monotonic() + (1800 if rate else 300)}

    store.register("usage", refresh_remote_usage, interval, lambda: _payg_remote_hosts() or ())
    store.register("local-usage", refresh_local, interval)
    store.register("antigravity", refresh_antigravity, interval)
    store.register("budget", refresh_budget, interval)
    store.register("rate", refresh_rate, 1800)

    def cached_remote(host: str) -> dict[str, Any]:
        sample = store.get("usage", host)
        result = dict(sample.value or {})
        if sample.error:
            result["error"] = str(sample.error)
        elif not result:
            result["pending"] = True
        return result

    def cached_antigravity() -> dict[str, Any]:
        sample = store.get("antigravity")
        return {"windows": [], "observed_at": None, **(sample.value or {}), "stale": sample.error is not None}

    @app.post("/api/usage/remote")
    async def usage_remote() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        host = payload.get("host") if isinstance(payload, dict) else None
        if not isinstance(host, str) or not host or not isinstance(payload.get("force"), bool):
            raise WebInputError("取得するホストを指定してください", next_action="利用枠画面を開き直して再取得する")
        hosts = await asyncio.to_thread(_payg_remote_hosts)
        if hosts is None or host not in hosts:
            raise WebInputError(
                "remote_hostsに登録したホストを指定してください", next_action="設定画面でremote_hostsを確認する"
            )
        if payload["force"]:
            store.request("usage", host)
        return json_no_store({"host": host, **cached_remote(host)})

    @app.post("/api/usage/account-setting")
    async def usage_account_setting() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("host"), str):
            raise WebInputError("アカウントの設定の内容が不正です", next_action="利用枠画面で値を選び直す")
        host = payload.pop("host")
        payload["action"] = "account-setting"
        try:
            if host:
                hosts = await asyncio.to_thread(_payg_remote_hosts)
                if hosts is None or host not in hosts:
                    raise ValueError("remote_hostsに登録したホストを指定してください")
                await asyncio.to_thread(settings_routes._remote_update, host, payload)
                store.request("usage", host, invalidate=True)
                store.request("settings", host, invalidate=True)
            else:
                await asyncio.to_thread(config_screen.update_settings, payload)
                store.request("local-usage", invalidate=True)
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            raise WebInputError(
                str(error) or "アカウントの設定を保存できません", next_action="入力を確かめ、利用枠画面で保存し直す"
            ) from error
        return json_no_store({"saved": True})

    @app.get("/usage")
    async def usage_index() -> quart.Response:
        return no_store(
            render_index(app.config["PLANS_CONTEXT"], safe_base_path(quart.request.root_path), "usage"),
            "text/html; charset=utf-8",
        )

    @app.get("/api/usage")
    async def usage_view() -> quart.Response:
        local = store.get("local-usage")
        display = dict(local.value or await asyncio.to_thread(_display_data))
        display["refreshing"] = refreshing
        display["antigravity_refreshing"] = agy_refreshing
        if local.error:
            display["refresh_failures"] = ["利用枠を取得できません。"]
        hosts = await asyncio.to_thread(_payg_remote_hosts)
        display["payg_remote_hosts"] = hosts
        display["remote_usage"] = {host: cached_remote(host) for host in hosts or ()}
        display["antigravity"] = cached_antigravity()
        remote_budgets = {}
        for host in hosts or ():
            entry = store.get("settings", host)
            settings = entry.value or {}
            remote_budgets[host] = {
                "payg_budget": settings.get("payg_budget", {}),
                "fetched_at": settings.get("fetched_at"),
                "pending": entry.value is None
                and entry.failures < 3
                and not isinstance(entry.error, settings_routes._ReadOnlyUnsupported),
                "legacy": isinstance(entry.error, settings_routes._ReadOnlyUnsupported),
                "error": settings_routes._read_failure_reason(entry.error) if entry.error else None,
            }
        display["remote_budgets"] = remote_budgets
        snapshot = dict(store.get("budget").value or {})
        week_start = payg_budget.week_start_jst().timestamp()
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
        return json_no_store({"hosts": await asyncio.to_thread(_payg_remote_hosts)})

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
