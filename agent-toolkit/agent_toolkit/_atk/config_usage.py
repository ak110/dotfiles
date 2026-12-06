"""利用枠の確認と、通常設定を変更しない期限付きの一時指定。"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from agent_toolkit._atk import config_settings, help_text, payg_peers
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import (
    claude_quota_guard,
    claude_usage_limit,
    codex_reserve,
    display_time,
    payg_budget,
    registry_index,
    session_registry,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.usage_settings import deadline, read_metadata, read_settings, settings_path, temporary_settings

MODEL_ORDER_POLICY = (
    "候補は工程別モデル設定の順に試す。"
    "利用枠の観測は残量・見込み表示、Claude委譲保護、reset判断に使い、候補の順序は変更しない。"
)
_OTHER_CANDIDATES = "工程別設定の他の候補と予算内の従量課金による起動は止めない"


def allowed_temporary_key(key: str) -> bool:
    return key in {
        *config_settings.MODEL_DEFAULTS,
        "claude_payg_weekly_budget_usd",
        "codex_payg_weekly_budget_usd",
        "claude_code_mode",
        "codex_fast_mode",
        "claude_usage_limit_wait",
        "codex_usage_limit_wait",
    }


def update_temporary(key: str | None, value: str | None, until: str | None) -> tuple[str | None, tuple[str, ...]] | None:
    if key is not None:
        if not allowed_temporary_key(key):
            raise ActionableError(
                f"{key}は一時指定の対象外",
                next_action="一時指定に使えるキーを `atk config temporary set --help` で確認する",
            )
        if value is not None:
            try:
                config_settings.validate_mutable_setting(key, value)
            except ValueError as error:
                raise ActionableError(
                    f"{key}の一時指定値が不正: {error}",
                    next_action=f"値を直して `atk config temporary set {key} <VALUE>` を再実行する",
                ) from error
    if until is not None:
        try:
            deadline(until)
        except ValueError as error:
            raise ActionableError(
                "一時指定の期限は時差付きISO 8601の日時で指定する",
                next_action="例: --until 2030-01-01T12:00:00+09:00 を付けて `atk config temporary set` を再実行する",
            ) from error
    changed_deadline = None
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            state = read_settings()
            if key is None:
                state.pop("values", None)
                state.pop("until", None)
            elif value is None:
                values = temporary_settings()
                values.pop(key, None)
                if values:
                    state["values"] = values
                else:
                    state.pop("values", None)
                    state.pop("until", None)
            else:
                values = temporary_settings()
                previous_until = state.get("until")
                others = tuple(sorted(values.keys() - {key}))
                old_time = deadline(previous_until) if isinstance(previous_until, str) and others else None
                new_time = deadline(until) if until is not None else None
                if others and old_time != new_time:
                    changed_deadline = (previous_until, others)
                values[key] = config_settings.normalize_setting(key, value)
                state.update(values=values, until=until)
            atomic_write(path, json.dumps(state, ensure_ascii=False) + "\n")
        finally:
            release_lock(lock)
    return changed_deadline


def profile_windows(observed: dict[str, Any]) -> list[dict[str, Any]]:
    profiles = {engine: read_metadata(engine) for engine in ("claude", "codex")}
    result = []
    for window in observed.get("windows", []):
        profile = profiles.get(window["engine"], {})
        contract = profile.get("contract", "")
        if profile.get("account") != window["account"]:
            continue
        if contract and not contract.startswith("unknown") and contract != window["contract"]:
            continue
        result.append(window)
    return result


def cli_windows(windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    display_fields = {"group", "severity", "is_active", "limit_name"}
    return [{key: value for key, value in window.items() if key not in display_fields} for window in windows]


def _cli_metadata(metadata: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    display_fields = {
        "claude": {"extra_usage_utilization"},
        "codex": {
            "weekly_window",
            "ordinaryUsageAllowed",
            "spendControlReached",
            "rateLimitReachedType",
            "credits",
            "reset_credit_details",
        },
    }
    return {
        engine: {key: value for key, value in profile.items() if key not in display_fields[engine]}
        for engine, profile in metadata.items()
    }


def _normalized_window(original: dict[str, Any]) -> dict[str, Any]:
    window = original.copy()
    kind, scope = window["window_id"], window["scope"]
    if window["engine"] != "claude":
        return window
    if kind in claude_usage_limit.REPORT_WINDOWS:
        kind, scope = claude_usage_limit.REPORT_WINDOWS[kind]
    elif kind in {"session", "weekly_all"}:
        scope = "all"
    elif kind == "weekly_scoped" and scope.startswith("{"):
        try:
            parts = json.loads(scope)
        except ValueError:
            parts = {}
        model = parts.get("model") if isinstance(parts, dict) else None
        if isinstance(model, dict):
            model = model.get("display_name")
        if isinstance(model, str):
            family = next((part for part in ("opus", "sonnet") if part in model.lower()), "")
            if family:
                scope = f"model:{family}"
    window.update(
        window_id=kind,
        scope=scope,
        aliases=sorted({original["window_id"], original["scope"], kind, scope}),
        duration_seconds={"session": 18000, "weekly_all": 604800, "weekly_scoped": 604800}.get(kind),
    )
    return window


def report_window_keys(windows: list[Any]) -> list[list[str]]:
    keys = {_display_key(_normalized_window(asdict(window)))[1:] for window in windows}
    return sorted([list(key) for key in keys])


def report_fetch(account: object) -> dict[str, Any] | None:
    fetches = usage_settings.read_settings().get("claude_report_fetches")
    fetch = fetches.get(account) if isinstance(fetches, dict) and isinstance(account, str) else None
    if (
        not isinstance(fetch, dict)
        or not isinstance(fetch.get("at"), (int, float))
        or not isinstance(fetch.get("windows"), list)
    ):
        return None
    return fetch


def drop_missing_from_report(windows: list[dict[str, Any]], fetch: dict[str, Any] | None) -> list[dict[str, Any]]:
    # pyfltr: allow-comment 最新の完全取得より前の観測で、その取得に無いClaudeの枠だけを除く。後で届いたイベントの枠は残す。
    if fetch is None:
        return windows
    reported = {tuple(key) for key in fetch["windows"] if isinstance(key, list)}
    return [
        window
        for window in windows
        if window["engine"] != "claude" or window["observed_at"] >= fetch["at"] or _display_key(window)[1:] in reported
    ]


def display_windows(windows: list[dict[str, Any]], history: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for original in windows:
        window = _normalized_window(original)
        grouped.setdefault(_display_key(window), []).append(window)

    visible = []
    for observations in grouped.values():
        ordered = sorted(observations, key=lambda window: window["observed_at"], reverse=True)
        latest = ordered[0]
        latest["usage_observed_at"] = latest["observed_at"]
        if latest["engine"] == "claude" and latest["used_percent"] is None and latest["resets_at"] is not None:
            candidates = [
                _normalized_window(prior)
                for prior in history or []
                if prior["engine"] == "claude"
                and prior["account"] == latest["account"]
                and prior["resets_at"] == latest["resets_at"]
                and prior["used_percent"] is not None
                and prior["observed_at"] < latest["observed_at"]
            ]
            older = [
                prior
                for prior in (*ordered[1:], *candidates)
                if prior["window_id"] == latest["window_id"]
                and prior["scope"] == latest["scope"]
                and prior["resets_at"] == latest["resets_at"]
                and prior["used_percent"] is not None
            ]
            if older:
                prior = max(older, key=lambda row: row["observed_at"])
                latest.update(used_percent=prior["used_percent"], usage_observed_at=prior["observed_at"])
        visible.append(latest)
    claude_accounts = {window["account"] for window in visible if window["engine"] == "claude"}
    for account in claude_accounts:
        own = [window for window in visible if window["engine"] == "claude" and window["account"] == account]
        kept = drop_missing_from_report(own, report_fetch(account))
        visible = [window for window in visible if window not in own or window in kept]

    def order(window: dict[str, Any]) -> tuple[str, str, float, str]:
        engine, kind, scope = _display_key(window)
        group = scope if engine == "claude" and kind == "weekly_scoped" else ""
        if engine == "codex" and window.get("limit_name") and window["limit_name"] != kind:
            group = window["limit_name"]
        return engine, group, -(window["duration_seconds"] or 0), kind

    return sorted(visible, key=order)


def claude_manual_reset_advice(
    rights: list[dict[str, Any]], windows: list[dict[str, Any]], *, enabled: bool, now: float
) -> list[dict[str, Any]]:
    reset_advice = []
    for right in rights:
        tight = enabled and any(
            window["engine"] == "claude"
            and window["account"] == right["account"]
            and window["used_percent"] is not None
            and window["used_percent"] >= 90
            and window["resets_at"] is not None
            and window["resets_at"] - now > 300
            and (right["scope"] in {"all", window["window_id"], window["scope"], *window.get("aliases", ())})
            for window in windows
        )
        reset_advice.append(
            {
                "id": right["id"],
                "until": right["until"],
                "scope": right["scope"],
                "recommended": tight and right["count"] > 0 and deadline(right["from"]) <= now < deadline(right["until"]),
                "action": (
                    "自動消費は未対応。https://claude.ai/settings/usage で対象と期限を確認して手動消費後、"
                    "在庫を更新しconfig usage --refreshで再取得"
                ),
            }
        )
    return reset_advice


def reset_editor_snapshot(
    windows: list[dict[str, Any]], history: list[dict[str, Any]], state: dict[str, Any]
) -> dict[str, Any]:
    claude = read_metadata("claude")
    codex = read_metadata("codex")
    failures = state.get("refresh_failures", []) if state.get("refresh_context") == usage_settings.context_id() else []
    return {
        "accounts": {
            "claude": {"account": claude.get("account"), "plan": claude.get("contract")},
            "codex": {"account": codex.get("permission_account"), "plan": codex.get("contract")},
        },
        "claude_inventory": state.get("claude_reset_inventory", []),
        "codex_weekly": codex.get("weekly_window"),
        "refresh_failed": bool(failures),
        "failed_engines": [
            engine for engine in ("codex", "claude") if any(failure.lower().startswith(f"{engine}:") for failure in failures)
        ],
        "windows": display_windows(windows, history),
    }


USAGE_WINDOW_FIELDS = (
    "engine",
    "window_id",
    "used_percent",
    "resets_at",
    "observed_at",
    "usage_observed_at",
    "scope",
    "aliases",
    "duration_seconds",
    "rejected",
    "group",
    "severity",
    "is_active",
    "limit_name",
)
USAGE_METADATA_FIELDS = {
    "claude": (
        "contract",
        "extra_usage_enabled",
        "extra_usage_spend",
        "extra_usage_limit",
        "extra_usage_utilization",
        "currency",
    ),
    "codex": (
        "contract",
        "ordinaryUsageAllowed",
        "spendControlReached",
        "rateLimitReachedType",
        "credits",
        "reset_available_count",
        "reset_credit_details",
    ),
}


def payg_share_lines(budget: payg_budget.PaygBudgetStatus) -> list[str]:
    """同じアカウント名の端末との合算の状態を、CLIの補足行として返す。 pyfltr: allow-comment"""
    prefix = f"アカウント{budget.account}"
    lines = []
    if budget.shared_hosts:
        lines.append(f"{prefix}: {'・'.join(budget.shared_hosts)}の使用額を合算")
    if budget.budget_settings:
        values = "、".join(f"{host or 'この端末'}={setting}" for host, setting in budget.budget_settings)
        lines.append(f"{prefix}: 設定不一致（{values}）。最小の上限で判定")
    for host, fetched_at in budget.stale_hosts:
        at = display_time.format_display_time(fetched_at)
        lines.append(f"{prefix}: {host}は確認不能（最終取得 {at}）。最後に取得した使用額で合算")
    if budget.missing_hosts:
        lines.append(f"{prefix}: {'・'.join(budget.missing_hosts)}の使用額を一度も取得できていないため、合計から除いて判定")
    return lines


def _account_key(engine: str, value: object) -> str | None:
    if not isinstance(value, str) or not value or value.startswith("unknown"):
        return None
    return hashlib.sha256(f"{engine}:{value}".encode()).hexdigest()


def usage_display_snapshot(observed: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    profiles = {engine: read_metadata(engine) for engine in USAGE_METADATA_FIELDS}
    windows = display_windows(profile_windows(observed), observed.get("history"))
    claude_account = profiles["claude"].get("account")
    result: dict[str, Any] = {
        "windows": [{key: window[key] for key in USAGE_WINDOW_FIELDS if key in window} for window in windows],
        "metadata": {
            engine: {key: profiles[engine][key] for key in fields if key in profiles[engine]}
            for engine, fields in USAGE_METADATA_FIELDS.items()
        },
        "accounts": {
            "claude": {"key": _account_key("claude", profiles["claude"].get("account_key")) if claude_account else None},
            "codex": {"key": _account_key("codex", profiles["codex"].get("account"))},
        },
        "report_fetch": report_fetch(claude_account),
        "claude_inventory": [
            {key: entry[key] for key in ("id", "scope", "count", "until") if key in entry}
            for entry in state.get("claude_reset_inventory", [])
            if not claude_account or entry.get("account") in (None, claude_account)
        ],
    }
    if state.get("refresh_context") == usage_settings.context_id():
        result.update(last_refresh_at=state.get("last_refresh_at"), refresh_failures=state.get("refresh_failures", []))
    return result


def update_claude_reset_right(payload: dict[str, Any], *, now: float | None = None) -> None:
    profile = read_metadata("claude")
    account = profile.get("account")
    if not isinstance(account, str) or not account:
        raise ValueError("このホストのClaudeアカウントを確認できません。利用枠を再取得してから操作してください")
    if payload.get("account_key") != _account_key("claude", profile.get("account_key")):
        raise ValueError("このホストのClaudeアカウントが画面の表示から変わりました。利用枠を再取得してから操作してください")
    operation = payload.get("operation")
    if operation == "remove":
        identifier = payload.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("削除するリセット権を選んでください")
        usage_settings.update_claude_reset_inventory(
            lambda entries: [entry for entry in entries if entry.get("id") != identifier or entry.get("account") != account]
        )
        return
    if operation != "add":
        raise ValueError("リセット権の操作が不正です")
    count, until, scope = payload.get("count"), payload.get("until"), payload.get("scope", "weekly_all")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise ValueError("リセット権の回数は1以上の整数で指定してください")
    if not isinstance(until, str) or not isinstance(scope, str) or not scope:
        raise ValueError("リセット権の期限と対象を指定してください")
    try:
        expires = deadline(until)
    except ValueError as error:
        raise ValueError("リセット権の期限は時差付きの日時で指定してください") from error
    current = time.time() if now is None else now
    if expires <= current:
        raise ValueError("リセット権の期限には今より後の日時を指定してください")
    started = datetime.datetime.fromtimestamp(current, datetime.UTC).isoformat()
    entry = {
        "id": f"web-{uuid.uuid4().hex}",
        "engine": "claude",
        "account": account,
        "scope": scope,
        "count": count,
        "from": started,
        "until": until,
    }
    usage_settings.update_claude_reset_inventory(lambda entries: [*entries, entry])


def build_parser(sub: Any) -> None:
    usage = help_text.add_command(
        sub,
        "usage",
        **help_text.HELP["atk config usage"],
    )
    usage.add_argument(
        "--set-claude-reset-inventory", metavar="JSON", help="Claudeのreset登録在庫を置き換える（許可は変更しない）"
    )
    usage.add_argument("--json", action="store_true", help="詳細をJSONで表示する")
    usage.add_argument("--refresh", action="store_true", help="両エンジンの利用枠を更新してから表示する")
    temporary = help_text.add_command(
        sub,
        "temporary",
        **help_text.HELP["atk config temporary"],
    )
    actions = help_text.add_subcommands(temporary, dest="temporary_action", required=False, show_help_when_missing=True)
    set_ = help_text.add_command(
        actions,
        "set",
        **help_text.HELP["atk config temporary set"],
    )
    set_.add_argument("key", help="一時指定する工程モデル・接続使用順・速度・待機方針の設定キー")
    set_.add_argument("value", help="通常設定と同じ書式の設定値")
    set_.add_argument("--until", help="タイムゾーンを含む期限。省略時は明示解除まで")
    clear = help_text.add_command(
        actions,
        "clear",
        **help_text.HELP["atk config temporary clear"],
    )
    clear.add_argument("key", nargs="?", help="このキーの一時指定だけを解除する。省略時は全て解除する。")
    show = help_text.add_command(
        actions,
        "show",
        **help_text.HELP["atk config temporary show"],
    )
    for command in (set_, clear, show):
        command.add_argument("--json", action="store_true", help="一時指定の状態をJSONで表示する")


def _display_key(window: dict[str, Any]) -> tuple[str, str, str]:
    return window["engine"], window["window_id"], window["scope"]


def _scope_label(scope: str) -> str:
    if scope in ("model:opus", "model:sonnet"):
        return scope.removeprefix("model:").capitalize()
    try:
        details = json.loads(scope)
    except ValueError:
        return "対象不明"
    if not isinstance(details, dict):
        return "対象不明"
    model = details.get("model")
    surface = details.get("surface")
    model_name = (
        _clean_display_label(model.get("display_name")) or _clean_display_label(model.get("id"))
        if isinstance(model, dict)
        else ""
    )
    surface_name = _clean_display_label(surface.get("display_name") if isinstance(surface, dict) else surface)
    if surface_name:
        return f"{model_name or 'モデル不明'}（{surface_name}）"
    return model_name or "対象不明"


def _clean_display_label(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _window_display_name(window: dict[str, Any]) -> str:
    engine, kind, scope = _display_key(window)
    if engine == "claude" and kind == "seven_day_overage_included":
        return "週の利用枠（追加利用分を含む）"
    period = {18_000: "5時間", 604_800: "週"}.get(window["duration_seconds"], "")
    target = kind
    if engine == "codex":
        name = window.get("limit_name")
        label = {"primary": "第1枠", "secondary": "第2枠"}.get(kind.removeprefix("codex:"))
        target = name if name and name != kind else label or kind
    elif kind in ("session", "weekly_all"):
        target = "全体"
    elif kind == "weekly_scoped":
        target = f"{_scope_label(scope)}（全体の週次枠の内数）"
    return " · ".join(filter(None, (period, target)))


def _display_weekday_time(value: float | None) -> str:
    return display_time.format_display_time(value, weekday=True)


def _claude_credit_status() -> str:
    try:
        observed_at = usage_observation.read_credit_shortage("claude")
    except OSError, ValueError:
        return "残高不足の観測を読み取れません"
    if observed_at is None:
        return "残高不足の観測なし"
    if time.time() - observed_at < usage_observation.CREDIT_SHORTAGE_TTL_SECONDS:
        status = "残高不足を期限内に観測。観測を保持する会話では使用順の後ろへ回します"
    else:
        status = "観測の期限切れのため次の委譲で再び試します"
    return f"{status}。最後の観測: {_display_weekday_time(observed_at)}"


def _quota_report(observed: dict[str, Any], raw_windows: list[dict[str, Any]], failures: list[str]) -> None:
    latest_raw: dict[tuple[str, str, str], dict[str, Any]] = {}
    for original in raw_windows:
        key = _display_key(_normalized_window(original))
        previous = latest_raw.get(key)
        if previous is None or previous["observed_at"] < original["observed_at"]:
            latest_raw[key] = original
    now = time.time()
    for window in display_windows(raw_windows, observed.get("history")):
        original = latest_raw[_display_key(window)]
        pace = observed.get("rates", {}).get(usage_observation.rate_key(usage_observation.QuotaWindow(**original)))
        pace_text = "不明" if pace is None else f"{pace:g}ポイント/稼働秒"
        resets = window["resets_at"]
        expired = resets is not None and resets <= now
        used = None if expired else window["used_percent"]
        remaining = "不明" if used is None else f"{math.floor((100 - used) * 100 + 0.5) / 100:g}%"
        observed_at = window["observed_at"]
        sampled = window["usage_observed_at"]
        engine = {"claude": "Claude", "codex": "Codex"}.get(window["engine"], window["engine"])
        old = sampled is not None and now - sampled >= 3600
        stale = old or sampled != observed_at or any(failure.startswith(f"{engine}:") for failure in failures)
        age = "（1時間以上前）" if old else ""
        basis = f"、前回の使用率の観測={_display_weekday_time(sampled)}{age}" if used is not None and stale else ""
        observation = f"、枠の観測={_display_weekday_time(observed_at)}" if not basis or sampled != observed_at else ""
        reset_label = "前回のリセット予定" if expired else "次回リセット"
        prediction = usage_forecast.forecast(window, now=now)
        forecast_note = f"、見込み={usage_forecast.format_forecast_ja(prediction)}"
        print(
            f"{engine} · {_window_display_name(window)}: 観測残量={remaining}、{reset_label}={_display_weekday_time(resets)}"
            f"{forecast_note}、ペース={pace_text}{observation}{basis}"
        )


def _codex_reserve(metadata: dict[str, Any]) -> dict[str, Any]:
    observed = codex_reserve.observed()
    if observed is None:
        contract = str(metadata.get("contract") or "")
        plan = "" if contract.startswith("unknown") else contract
        return {"plan": plan, "threshold": codex_reserve.threshold(plan), "used_percent": None, "reached": False}
    return {
        "plan": observed.plan,
        "threshold": observed.threshold,
        "used_percent": observed.used_percent,
        "reached": observed.reached,
    }


def dispatch(
    args: argparse.Namespace,
    *,
    resolve: Callable[[str], str],
    refresh: Callable[..., None] | None,
) -> None:
    if args.config_subcommand == "temporary":
        change = None
        if args.temporary_action == "set":
            change = update_temporary(args.key, args.value, args.until)
        elif args.temporary_action == "clear":
            update_temporary(args.key, None, None)
        state = read_settings()
        effective = temporary_settings()
        temporary = {key: state.get(key) for key in ("values", "until")}
        if args.json or not is_human_terminal(sys.stdout):
            print(json.dumps({"temporary": temporary, "effective": effective}, ensure_ascii=False))
        elif temporary["values"]:
            if change is not None:
                old_until, affected = change
                print(f"既存の一時指定の期限を変更: {old_until or '明示解除まで'} → {args.until or '明示解除まで'}")
                for key in affected:
                    print(f"  対象: {key}")
            print(f"一時指定の期限: {temporary['until'] or '明示解除まで'}")
            order = {key: index for index, key in enumerate(config_settings.MUTABLE_KEY_DEFAULTS)}
            for key, value in sorted(temporary["values"].items(), key=lambda item: order.get(item[0], len(order))):
                status = "適用期間内" if key in effective else "期限切れ"
                print(f"{key}: {value}（{status}）")
        else:
            print("一時指定はない。通常設定を使う。")
        return
    if args.set_claude_reset_inventory is not None:
        usage_settings.save_claude_reset_inventory(args.set_claude_reset_inventory)
    if args.refresh:
        if refresh is None:
            raise ValueError("利用枠の更新機能が接続されていない")
        refresh(force=True)
    observed = usage_observation.snapshot(include_history=not args.json)
    visible_windows = profile_windows(observed)
    settings = read_settings()
    metadata = {engine: read_metadata(engine) for engine in ("claude", "codex")}
    claude_rights = settings.get("claude_reset_inventory", [])
    reset_advice = claude_manual_reset_advice(
        claude_rights, display_windows(visible_windows), enabled=resolve("claude_auto_reset") == "true", now=time.time()
    )
    remote_hosts = config_settings.parse_remote_hosts(resolve("remote_hosts"))
    budgets = [
        payg_peers.shared_status(
            payg_budget.check_payg_budget(
                engine,
                resolve(payg_budget.budget_setting_key(engine)),
                codex_payg_provider=resolve("codex_payg_provider"),
                include_usage_when_disabled=True,
                account=payg_budget.parse_account(resolve(payg_budget.account_setting_key(engine))),
            ),
            remote_hosts,
        )
        for engine in payg_budget.ENGINES
    ]
    reserve = _codex_reserve(metadata["codex"])
    claude_guard, claude_short_guard = claude_quota_guard.pacing_status(enabled=resolve("claude_worker_quota_guard") == "true")
    if not args.json:
        print(MODEL_ORDER_POLICY)
        for engine in ("claude", "codex"):
            if not any(window["engine"] == engine for window in visible_windows):
                print(f"{engine}: 利用枠は取得不明。config usage --refreshで取得する")
        failures = (
            settings.get("refresh_failures", []) if settings.get("refresh_context") == usage_settings.context_id() else []
        )
        _quota_report(observed, visible_windows, failures)
        if resolve("claude_credits_env"):
            print(f"Claude APIクレジット: {_claude_credit_status()}")
        for budget in budgets:
            label = f"{budget.engine.capitalize()} 従量課金 週次予算"
            if budget.unlimited:
                print(f"{label}: 無制限（今週の推定使用額=${budget.used_usd:.2f}）")
            elif budget.budget_usd is not None and budget.budget_usd > 0:
                remaining = budget.remaining_usd or 0.0
                print(
                    f"{label}: 上限=${budget.budget_usd:.2f}、今週の推定使用額=${budget.used_usd:.2f}、"
                    f"残額=${remaining:.2f}（月曜0:00 JST起点）"
                )
            else:
                print(f"{label}: 禁止（0）")
            for line in payg_share_lines(budget):
                print(f"  {line}")
        count = metadata["codex"].get("reset_available_count")
        count_text = f"{count:g}回" if count is not None else "未取得"
        print(f"Codex リセット権 在庫: {count_text}")
        used = reserve["used_percent"]
        print(
            f"Codex 週次の取り置き: プラン={reserve['plan'] or '不明'}、閾値={reserve['threshold']:g}%、"
            f"使用率={'未取得' if used is None else f'{used:g}%'}"
            "（閾値以上ではCodexのサブスク接続による新規起動と新しいturnを止める"
            f"{'。現在停止中' if reserve['reached'] else ''}。{_OTHER_CANDIDATES}）"
        )
        for label, guard in (("週次", claude_guard), ("5時間枠", claude_short_guard)):
            print(
                f"Claude {label}のペース保護: 設定={'有効' if guard['enabled'] else '無効'}、"
                f"閾値={guard['threshold']}%、見込み={guard['forecast']}"
                f"（見込み{guard['threshold']}%超ではClaudeのサブスク接続による新規起動を止める"
                f"{'。現在停止中' if guard['blocked'] else ''}。{_OTHER_CANDIDATES}）"
            )
        registered = sum(right["count"] for right in claude_rights)
        print(f"Claude リセット権 登録在庫: {registered}回（対象・期限はconfig usage --json）")
        for advice in reset_advice:
            if advice["recommended"]:
                print(f"Claudeの手動リセットを推奨: {advice['action']}")
        for failure in failures:
            print(f"取得失敗: {failure}")
        if failures:
            print("取得失敗の理由を確認し、atk config usage --refreshで再取得する")
        return
    normal = config_settings.load_config()
    model_settings = {
        key: {
            "stored": normal.get(key, default),
            "effective": resolve(key),
            "environment_override": bool(os.environ.get(config_settings.config_env_name(key))),
        }
        for key, default in config_settings.MODEL_DEFAULTS.items()
    }
    running = []
    for session_id in registry_index.pending_session_ids():
        info = session_registry.resolve(session_id).resume_info
        if info is not None and info.status == "running":
            running.append(
                {
                    "session_id": session_id,
                    "engine": info.engine,
                    "model": info.model,
                    "effort": info.effort,
                    "model_type": info.model_type,
                    "fast_mode": info.fast_mode,
                }
            )
    print(
        json.dumps(
            {
                "usage": {
                    **observed,
                    "windows": cli_windows(visible_windows),
                    "current_windows": cli_windows(observed["current_windows"]),
                },
                "model_order_policy": MODEL_ORDER_POLICY,
                "settings": model_settings,
                "temporary": {key: settings.get(key) for key in ("values", "until")},
                "metadata": _cli_metadata(metadata),
                "refresh_failures": settings.get("refresh_failures", []),
                "running_sessions": running,
                "application_boundary": "稼働中のturnは終了させず、次の新規起動・継続境界で実効候補を適用",
                "payg_budget": {budget.engine: budget.to_json() for budget in budgets},
                "codex_weekly_reserve": reserve,
                "claude_weekly_quota_guard": claude_guard,
                "claude_five_hour_quota_guard": claude_short_guard,
                "claude_reset_inventory": claude_rights,
                "claude_reset_advice": reset_advice,
            },
            ensure_ascii=False,
        )
    )
