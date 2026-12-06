import asyncio
import datetime
import subprocess
import time
from typing import Any

import quart

from agent_toolkit._atk import config, config_usage, payg_peers, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_exchange
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, render_index, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import claude_quota_guard, payg_budget, process_tree, usage_observation, usage_settings


def _reset_setting() -> dict[str, Any]:
    try:
        enabled = config.resolve_mutable_setting("claude_auto_reset") == "true"
    except (OSError, ValueError) as error:
        return {"enabled": None, "error": f"設定を読み取れません: {error}"}
    return {"enabled": enabled}


def _claude_quota_guard(now: float) -> dict[str, Any]:
    try:
        enabled = config.resolve_mutable_setting("claude_worker_quota_guard") == "true"
    except OSError, ValueError:
        enabled = True
    return claude_quota_guard.status(enabled=enabled, now=now)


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
    result.update(reset_settings={"claude": _reset_setting()}, claude_quota_guard=_claude_quota_guard(now))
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
        "claude_inventory": [
            {key: entry[key] for key in ("scope", "count", "until") if key in entry}
            for entry in editor.get("claude_inventory") or []
            if isinstance(entry, dict)
        ],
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
    agy_task: asyncio.Task[None] | None = None
    agy_reclaim: process_tree.ReclaimError | None = None
    agy_windows: list[dict[str, Any]] = []
    agy_checked_at = float("-inf")
    agy_observed_at: float | None = None
    agy_stale = False
    rate_task: asyncio.Task[None] | None = None
    rate: dict[str, str | float] | None = None
    rate_expires_at = float("-inf")
    payg_observations: dict[str, tuple[float, dict[str, Any]]] = {}
    payg_attempt: tuple[float, list[str]] | None = None

    async def refresh_rate() -> None:
        nonlocal rate, rate_expires_at
        rate = await asyncio.to_thread(usage_exchange.fetch_daily_rate)
        rate_expires_at = time.monotonic() + (1800 if rate else 300)

    async def refresh_antigravity() -> None:
        nonlocal agy_windows, agy_checked_at, agy_observed_at, agy_stale, agy_reclaim
        try:
            if agy_reclaim is not None:
                if await asyncio.to_thread(agy_reclaim.retry):
                    return
                agy_reclaim = None
            agy_windows = await asyncio.to_thread(usage_refresh.read_antigravity_usage)
        except process_tree.ReclaimError as error:
            agy_reclaim = error
            agy_stale = True
        except OSError, ValueError, subprocess.TimeoutExpired:
            agy_stale = True
        else:
            agy_observed_at = time.time() if agy_windows else None
            agy_stale = False
        finally:
            agy_checked_at = time.monotonic()

    remote_usage: dict[str, dict[str, Any]] = {}
    remote_checked: dict[str, float] = {}
    remote_tasks: dict[str, asyncio.Task[None]] = {}

    async def refresh_remote_usage(host: str) -> None:
        try:
            result = await asyncio.to_thread(_remote_usage, host)
        finally:
            remote_checked[host] = time.monotonic()
        previous = remote_usage.get(host, {})
        # pyfltr: allow-comment 取得に失敗したホストも前回の値を残し、失敗はホスト名で示す。
        remote_usage[host] = {**({"usage": previous["usage"]} if "usage" in previous else {}), **result}
        if "usage" in result:
            remote_usage[host].pop("error", None)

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
        task = remote_tasks.get(host)
        due = (
            payload["force"]
            or "error" in remote_usage.get(host, {"error": ""})
            or time.monotonic() - remote_checked.get(host, float("-inf")) >= usage_refresh.DISPLAY_REFRESH_INTERVAL_SEC
        )
        if (task is None or task.done()) and due:
            task = remote_tasks[host] = asyncio.create_task(refresh_remote_usage(host))
        if task is not None and not task.done():
            await asyncio.shield(task)
        return json_no_store({"host": host, **remote_usage.get(host, {})})

    @app.post("/api/usage/claude-reset-right")
    async def usage_claude_reset_right() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("host"), str):
            raise WebInputError("リセット権の登録内容が不正です", next_action="利用枠画面で回数と期限を入力し直す")
        host = payload.pop("host")
        payload["action"] = "claude-reset-right"
        try:
            if host:
                hosts = await asyncio.to_thread(_payg_remote_hosts)
                if hosts is None or host not in hosts:
                    raise ValueError("remote_hostsに登録したホストを指定してください")
                await asyncio.to_thread(settings_routes._remote_update, host, payload)
                remote_checked.pop(host, None)
            else:
                await asyncio.to_thread(config.update_settings, payload)
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            raise WebInputError(
                str(error) or "リセット権を保存できません", next_action="入力を確かめ、利用枠画面で保存し直す"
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
        display = await asyncio.to_thread(_display_data)
        display["payg_remote_hosts"] = await asyncio.to_thread(_payg_remote_hosts)
        display["remote_usage"] = {
            host: remote_usage[host] for host in display["payg_remote_hosts"] or () if host in remote_usage
        }
        snapshot: dict[str, Any] = {}
        current_week = payg_budget.week_start_jst().timestamp()
        observations = {engine: entry for engine, entry in payg_observations.items() if entry[0] >= current_week}
        if observations:
            snapshot["budgets"] = {engine: data for engine, (_, data) in observations.items()}
            snapshot["budget_observed_at"] = {engine: observed_at for engine, (observed_at, _) in observations.items()}
        if payg_attempt is not None and payg_attempt[0] >= current_week and payg_attempt[1]:
            snapshot["budget_failures"] = payg_attempt[1]
        rate_ttl = rate_expires_at - time.monotonic()
        if rate is not None and rate_ttl > 0:
            snapshot.update(rate=rate, rate_ttl=rate_ttl)
        if snapshot:
            display["payg_snapshot"] = snapshot
        return json_no_store(display)

    @app.get("/api/usage/payg-budget")
    async def usage_payg_budget() -> quart.Response:
        nonlocal payg_attempt
        observed_at = time.time()
        budgets = await asyncio.to_thread(_payg_budgets)
        if payg_attempt is None or observed_at >= payg_attempt[0]:
            payg_attempt = observed_at, [engine for engine in payg_budget.ENGINES if not budgets.get(engine)]
        for engine, budget in budgets.items():
            previous = payg_observations.get(engine)
            if budget and (previous is None or observed_at >= previous[0]):
                payg_observations[engine] = observed_at, budget
        return json_no_store(budgets)

    @app.get("/api/usage/payg-hosts")
    async def usage_payg_hosts() -> quart.Response:
        return json_no_store({"hosts": await asyncio.to_thread(_payg_remote_hosts)})

    @app.get("/api/usage/exchange-rate")
    async def usage_exchange_rate() -> quart.Response:
        nonlocal rate_task
        if (rate_task is None or rate_task.done()) and time.monotonic() >= rate_expires_at:
            rate_task = asyncio.create_task(refresh_rate())
        if rate_task is not None and not rate_task.done():
            await asyncio.shield(rate_task)
        response = json_no_store({"rate": rate})
        if rate is not None:
            response.headers["X-Atk-Rate-Ttl"] = str(max(0.0, rate_expires_at - time.monotonic()))
        return response

    @app.post("/api/usage/antigravity")
    async def usage_antigravity() -> quart.Response:
        nonlocal agy_task
        payload = await quart.request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("force"), bool):
            raise WebInputError("取得方法を指定してください", next_action="利用枠画面を開き直して再取得する")
        due = time.monotonic() - agy_checked_at >= usage_refresh.DISPLAY_REFRESH_INTERVAL_SEC
        if (agy_task is None or agy_task.done()) and (due or payload["force"]):
            agy_task = asyncio.create_task(refresh_antigravity())
        if agy_task is not None and not agy_task.done():
            # HTTPリクエストが取り消されても、取得または同じ子の回収が終わるまで所有を保つ。 pyfltr: allow-comment
            await asyncio.shield(agy_task)
        return json_no_store({"windows": agy_windows, "observed_at": agy_observed_at, "stale": agy_stale})

    @app.post("/api/usage/reset-setting")
    async def usage_reset_setting() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        if not isinstance(payload, dict) or payload.get("engine") != "claude" or not isinstance(payload.get("enabled"), bool):
            raise WebInputError("リセット設定が不正です", next_action="利用枠画面で有効か無効を選ぶ")
        engine = payload["engine"]
        try:
            await asyncio.to_thread(
                config.update_settings,
                {
                    "action": "set",
                    "key": "claude_auto_reset",
                    "value": str(payload["enabled"]).lower(),
                },
            )
        except (OSError, ValueError) as error:
            raise WebInputError(str(error), next_action="設定と共有先を確認してから利用枠画面で再取得する") from error
        try:
            return json_no_store(await asyncio.to_thread(_display_data))
        except OSError, ValueError:
            return json_no_store(
                {
                    "reset_settings": {engine: {"enabled": payload["enabled"]}},
                    "observation_error": "利用枠を読み取れません。利用枠の観測を再取得してください。",
                }
            )

    @app.post("/api/usage/refresh")
    async def usage_refresh_request() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("force"), bool):
            raise WebInputError("取得方法を指定してください", next_action="利用枠画面を開き直して再取得する")
        try:
            state = await asyncio.to_thread(usage_refresh.refresh_for_display, force=payload["force"])
            return json_no_store(await asyncio.to_thread(_display_data, state))
        except (OSError, ValueError) as error:
            raise WebInputError(
                "利用枠の取得結果を保存または読み取りできません", next_action="保存先を確認して再取得する"
            ) from error
