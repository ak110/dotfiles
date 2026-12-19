"""利用枠の確認と、通常設定を変更しない期限付きの一時指定。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from typing import Any

from agent_toolkit._atk import config_resolution, config_settings, config_stage_models, help_text, payg_peers
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import (
    claude_quota_guard,
    claude_usage_limit,
    codex_fast_mode,
    codex_reserve,
    display_time,
    payg_budget,
    payg_spending,
    registry_index,
    session_registry,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.usage_settings import deadline, read_metadata, read_settings, settings_path, temporary_settings
lazy from agent_toolkit._atk import usage_control


def _payg_reservation_text(budget: payg_budget.PaygBudgetStatus) -> str:
    """残額とは別に、この端末の財布の仮計上と、新しい従量課金の起動に使える額を返す。  pyfltr: allow-comment"""
    try:
        reserved = payg_spending.default().reserved_usd(budget.engine, budget.account)
    except OSError, ValueError:
        return "、仮計上=取得不明"
    available = max(0.0, (budget.remaining_usd or 0.0) - reserved - budget.margin_usd)
    qualification = "（精算前の参考額。仮計上は終了済みの未精算分も含む）" if reserved > 0 else ""
    return f"、仮計上=${reserved:.2f}、新しい起動に使える額=${available:.2f}{qualification}"


MODEL_ORDER_POLICY = "上書きのない工程は期間配分の判断に任せ、判断がなければ移行時の初回候補を使う。"
_OTHER_CANDIDATES = "工程の他の候補と予算内の従量課金による起動は止めない"


def stage_models_view() -> list[dict[str, Any]]:
    """工程ごとの現在の候補列と出所を返す。読めない工程は`error`に理由を入れる。  pyfltr: allow-comment"""
    rows: list[dict[str, Any]] = []
    for stage in config_settings.MODEL_TYPES:
        try:
            candidates, origin = config_resolution.stage_model_candidates(stage)
        except ValueError as error:
            rows.append({"stage": stage, "candidates": None, "origin": None, "error": str(error)})
            continue
        rows.append({"stage": stage, "candidates": candidates, "origin": origin})
    return rows


def stage_model_lines() -> list[str]:
    lines = [MODEL_ORDER_POLICY]
    for row in stage_models_view():
        if row["candidates"] is None:
            lines.append(f"{row['stage']}: 取得不可（{row['error']}）")
        else:
            lines.append(f"{row['stage']}: {row['candidates']}（出所: {config_resolution.STAGE_ORIGINS[row['origin']]}）")
    return lines


def allowed_temporary_key(key: str) -> bool:
    return key in usage_settings.TEMPORARY_KEYS


def _claude_account(state: dict[str, Any]) -> str:
    account = state.get("metadata", {}).get(f"{usage_settings.context_id()}:claude", {}).get("account")
    if not account:
        raise ActionableError("Claudeの対象アカウントが不明", next_action="atk config usage --refreshで確認する")
    return account


def _temporary_view(state: dict[str, Any]) -> dict[str, Any]:
    values = usage_settings.temporary_values(state)
    until, reserve_until = usage_settings.temporary_deadlines(state)
    return {"values": values or None, "until": until, usage_settings.CLAUDE_RESERVE_UNTIL: reserve_until}


def update_temporary(
    key: str | None, value: str | None, until: str | None, *, keep_until: bool = False
) -> tuple[str | None, tuple[str, ...]] | None:
    if key is not None:
        if key in config_settings.RETIRED_PERMISSIONS:
            raise ValueError(Check.MISTAKE.explain(config_settings.PERMISSION_GUIDANCE))
        if key in config_settings.MODEL_DEFAULTS:
            raise ActionableError(
                Check.MISTAKE.explain(
                    f"{key}は一時指定の対象外。代わりに{key}sを指定してください。{config_settings.STAGE_MODEL_GUIDANCE}"
                ),
                next_action="`atk config usage`で現在の候補を確認する",
            )
        if not allowed_temporary_key(key):
            raise ActionableError(
                Check.MISTAKE.explain(f"{key}は一時指定の対象外"),
                next_action="一時指定に使えるキーを `atk config temporary set --help` で確認する",
            )
        if value is not None:
            try:
                if key in usage_settings.STAGE_MODEL_KEYS and not value:
                    raise ValueError(Check.MISTAKE.explain("候補を1つ以上指定してください"))
                if key == usage_settings.CLAUDE_RESERVE_KEY:
                    if value != "off" or not until:
                        raise ValueError(Check.MISTAKE.explain("off と --until <次回リセットの日時> を指定してください"))
                else:
                    config_settings.validate_mutable_setting(key, value)
            except ValueError as error:
                raise ActionableError(
                    Check.MISTAKE.explain(f"{key}の一時指定値が不正: {error}"),
                    next_action=f"値を直して `atk config temporary set {key} <VALUE>` を再実行する",
                ) from error
    if until is not None:
        try:
            deadline(until)
        except ValueError as error:
            raise ActionableError(
                Check.MISTAKE.explain("一時指定の期限は時差付きISO 8601の日時で指定する"),
                next_action="例: --until 2030-01-01T12:00:00+09:00 を付けて `atk config temporary set` を再実行する",
            ) from error
    if key is not None and value is not None:
        config_stage_models.check_new_candidates(key, value, temporary=True)
    changed_deadline = None
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            state = read_settings()
            values: dict[str, str] = {}
            shared_until = release = None
            if key is not None:
                values = temporary_settings(state)
                shared_until, _ = usage_settings.temporary_deadlines(state)
                release = usage_settings.claude_reserve_release(state) if usage_settings.CLAUDE_RESERVE_KEY in values else None
                values.pop(usage_settings.CLAUDE_RESERVE_KEY, None)
            if key == usage_settings.CLAUDE_RESERVE_KEY:
                release = None if value is None else {"until": until, "account": _claude_account(state)}
            elif key is not None and value is None:
                values.pop(key, None)
            elif key is not None and value is not None:
                if keep_until:
                    until = shared_until if values else None
                others = tuple(sorted(values.keys() - {key}))
                old_time = deadline(shared_until) if isinstance(shared_until, str) and others else None
                new_time = deadline(until) if until is not None else None
                if others and old_time != new_time:
                    changed_deadline = (shared_until, others)
                values[key] = config_settings.normalize_setting(key, value)
                shared_until = until
            for name in ("values", "until", "reserve_account", usage_settings.CLAUDE_RESERVE_UNTIL):
                state.pop(name, None)
            if values:
                state.update(values=values, until=shared_until)
            if release is not None:
                state.update({usage_settings.CLAUDE_RESERVE_UNTIL: release["until"], "reserve_account": release["account"]})
            atomic_write(path, json.dumps(state, ensure_ascii=False) + "\n")
        finally:
            release_lock(lock)
    return changed_deadline


def profile_windows(observed: Mapping[str, Any]) -> list[dict[str, Any]]:
    profiles = {engine: read_metadata(engine) for engine in ("claude", "codex")}
    result = []
    for window in observed.get("windows", []):
        if window["engine"] not in profiles:
            result.append(window)
            continue
        profile = profiles[window["engine"]]
        contract = profile.get("contract", "")
        if profile.get("account") != window["account"]:
            continue
        if contract and not contract.startswith("unknown") and contract != window["contract"]:
            continue
        result.append(window)
    return result


def cli_windows(windows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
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


def normalized_window(original: Mapping[str, Any]) -> dict[str, Any]:
    window = dict(original)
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
        duration_seconds=usage_forecast.known_window_duration_seconds(kind),
    )
    return window


def report_window_keys(windows: list[Any]) -> list[list[str]]:
    keys = {_display_key(normalized_window(asdict(window)))[1:] for window in windows}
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
    # pyfltr: allow-comment 最新の完全取得より前の観測で、その取得にないClaudeの枠だけを除く。後で届いたイベントの枠は残す。
    if fetch is None:
        return windows
    reported = {tuple(key) for key in fetch["windows"] if isinstance(key, list)}
    return [
        window
        for window in windows
        if window["engine"] != "claude" or window["observed_at"] >= fetch["at"] or _display_key(window)[1:] in reported
    ]


def display_windows(
    windows: Sequence[Mapping[str, Any]], history: Sequence[Mapping[str, Any]] | None = None
) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for original in windows:
        window = normalized_window(original)
        grouped.setdefault(_display_key(window), []).append(window)

    visible = []
    for observations in grouped.values():
        ordered = sorted(observations, key=lambda window: window["observed_at"], reverse=True)
        latest = {**ordered[0], "usage_observed_at": ordered[0]["observed_at"]}
        if latest["engine"] == "claude" and latest["used_percent"] is None:
            candidates = [
                normalized_window(prior)
                for prior in history or []
                if prior["engine"] == "claude" and prior["account"] == latest["account"]
            ]
            latest = usage_observation.carry_claude_usage(latest, (*ordered[1:], *candidates))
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


def reset_editor_snapshot(
    windows: list[dict[str, Any]], history: Sequence[Mapping[str, Any]], state: dict[str, Any]
) -> dict[str, Any]:
    claude = read_metadata("claude")
    codex = read_metadata("codex")
    failures = state.get("refresh_failures", []) if state.get("refresh_context") == usage_settings.context_id() else []
    return {
        "accounts": {
            "claude": {"account": claude.get("account"), "plan": claude.get("contract")},
            "codex": {"account": codex.get("permission_account"), "plan": codex.get("contract")},
        },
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


def _display_account(engine: str, profile: dict[str, Any]) -> str | None:
    return config_settings.account_identifier(engine, profile.get("account_key" if engine == "claude" else "account"))


def account_display_key(engine: str) -> str | None:
    """画面がアカウントの照合に使う鍵（端末をまたいで一致する識別子のハッシュ）を返す。  pyfltr: allow-comment"""
    profile = read_metadata(engine)
    return _account_key(engine, profile.get("account_key" if engine == "claude" else "account"))


def _setting_origin(key: str, account: str) -> str:
    return "account" if key in config_settings.account_row(account) else "default"


def fast_start_snapshot() -> dict[str, str] | None:
    """このホストで最後にCodexの委譲を起動したときの速度の判定を、画面と一覧の表示の形で返す。  pyfltr: allow-comment"""
    previous = codex_fast_mode.latest_start_decision()
    if previous is None:
        return None
    instant, decision = previous
    speed = "高速" if decision.tier == "priority" else "通常"
    if decision.source == "allocation":
        return {"at": instant, "speed": speed, "source": "期間配分の判断", "reason": decision.explanation}
    if decision.automatic is False:
        return {"at": instant, "source": "廃止した設定の明示指定", "reason": decision.explanation}
    if decision.automatic is None or decision.source == "legacy":
        return {"at": instant, "source": "出所の記録なし", "reason": "自動判定かどうかを確認できない"}
    start = {
        "at": instant,
        "reason": decision.explanation,
        "source": {"current": "今回確認", "previous": "直前の成功判定", "unavailable": "確認不能"}[decision.source],
    }
    if decision.source != "unavailable":
        # 自動判定が高速を選ぶのは対象契約の同額期間内だけで、対象外の接続は通常になる。  pyfltr: allow-comment
        start["speed"] = "高速・同額期間" if decision.tier == "priority" else "通常"
    return start


def account_settings_view(profiles: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """アカウントごとの設定の現在値と出所を、観測したアカウントがあるengineについて返す。  pyfltr: allow-comment"""
    view: dict[str, Any] = {}
    for engine, keys in config_settings.ACCOUNT_SETTING_KEYS.items():
        account = _display_account(engine, profiles[engine])
        if account is None:
            continue
        view[engine] = [
            {
                "key": key,
                "value": config_resolution.resolve_mutable_setting(key, account=account),
                "origin": _setting_origin(key, account),
                "choices": list(config_settings.SETTING_CHOICES.get(key, ())),
                "description": config_settings.setting_description(key),
                "format": config_settings.setting_format(key),
            }
            for key in keys
        ]
    return view


def _display_window(window: dict[str, Any], now: float) -> dict[str, Any]:
    """画面へ渡す枠。Claudeの全体週次枠には、保護と同じ直近の消費速度の見込みを`forecast`で添える。  pyfltr: allow-comment

    画面はこの値があれば使い、無い枠（他の枠と、値を渡さない旧版の端末）は窓の開始からの平均で計算する。
    """
    result = {key: window[key] for key in USAGE_WINDOW_FIELDS if key in window}
    if window.get("engine") == "claude" and window.get("window_id") == "weekly_all" and window.get("scope") == "all":
        prediction = claude_quota_guard.recent_forecast(window, claude_quota_guard.weekly_history(window, now), now)
        if prediction.kind in {"exhausted", "sufficient"}:
            result["forecast"] = asdict(prediction)
    return result


def usage_display_snapshot(observed: Mapping[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    profiles = {engine: read_metadata(engine) for engine in USAGE_METADATA_FIELDS}
    # agyは画面が`/api/usage/antigravity`で直接取得して表示するため、観測を重ねない。  # pyfltr: allow-comment
    observed_windows = [window for window in profile_windows(observed) if window["engine"] in USAGE_METADATA_FIELDS]
    windows = display_windows(observed_windows, observed.get("history"))
    now = time.time()
    claude_account = profiles["claude"].get("account")
    result: dict[str, Any] = {
        "windows": [_display_window(window, now) for window in windows],
        "metadata": {
            engine: {key: profiles[engine][key] for key in fields if key in profiles[engine]}
            for engine, fields in USAGE_METADATA_FIELDS.items()
        },
        "accounts": {
            "claude": {"key": _account_key("claude", profiles["claude"].get("account_key")) if claude_account else None},
            "codex": {"key": _account_key("codex", profiles["codex"].get("account"))},
        },
        "report_fetch": report_fetch(claude_account),
        "account_settings": account_settings_view(profiles),
    }
    if state.get("refresh_context") == usage_settings.context_id():
        result.update(last_refresh_at=state.get("last_refresh_at"), refresh_failures=state.get("refresh_failures", []))
    return result


def build_parser(sub: Any) -> None:
    usage = help_text.add_command(
        sub,
        "usage",
        **help_text.HELP["atk config usage"],
    )
    usage.add_argument("--json", action="store_true", help="詳細をJSONで表示する")
    usage.add_argument("--refresh", action="store_true", help="両エンジンの利用枠を更新してから表示する")
    usage.add_argument(
        "--allocation",
        "--work-revision",
        "--decision-file",
        dest="removed_allocation",
        nargs="?",
        const="",
        help=argparse.SUPPRESS,
    )
    allocation = help_text.add_command(sub, "allocation", **help_text.HELP["atk config allocation"])
    allocation.add_argument(
        "action",
        choices=("snapshot", "claim", "commit"),
        help="snapshotは読み取りのみ。claimは見直しの所有を取り、commitは判断を保存する",
    )
    allocation.add_argument("--work-revision", help="claim用。締切・優先度・見込みを変えた仕事の版。変化がなければ省略")
    allocation.add_argument(
        "--reset-check",
        action="store_true",
        help="claim用。役割allocation-reset-checkだけが使う。保存済みの判断が有効な間も所有を取り、リセット権の判断を確かめる",
    )
    allocation.add_argument(
        "--decision-file",
        type=pathlib.Path,
        help="commit用のJSON。claimの応答のsubmission_schemaに従い、受け取ったclaimをそのままdecisionと組にする。"
        "next_review_atは現在より後、30分以内のUnix時刻（秒）",
    )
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
    set_.add_argument(
        "key", help="一時指定する工程別モデル（execute_modelsなど）・週予算・Code Modeの設定キー、またはclaude_weekly_reserve"
    )
    set_.add_argument("value", help="通常設定と同じ書式の設定値")
    set_.add_argument(
        "--until", help="タイムゾーンを含む期限。claude_weekly_reserveの期限は単独で、ほかのキーは共通。省略時は明示解除まで"
    )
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
    elif engine == "agy":
        target = window.get("limit_name") or kind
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
        status = "残高不足を期限内に観測。同じクレジット設定の会話では使用順の後ろへ回します"
    else:
        status = "観測の期限切れのため次の委譲で再び試します"
    return f"{status}。最後の観測: {_display_weekday_time(observed_at)}"


def _quota_report(observed: Mapping[str, Any], raw_windows: list[dict[str, Any]], failures: list[str]) -> None:
    latest_raw: dict[tuple[str, str, str], dict[str, Any]] = {}
    for original in raw_windows:
        key = _display_key(normalized_window(original))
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
        if window["engine"] == "claude" and window["window_id"] == "weekly_all" and window["scope"] == "all":
            # 保護の判定と同じ直近の消費速度で見込みを出し、保護の行と一致させる。  # pyfltr: allow-comment
            prediction = claude_quota_guard.recent_forecast(window, claude_quota_guard.weekly_history(window, now), now)
        else:
            prediction = usage_forecast.forecast(window, now=now)
        forecast_note = f"、見込み={usage_forecast.format_forecast_ja(prediction)}"
        print(
            f"{engine} · {_window_display_name(window)}: 観測残量={remaining}、{reset_label}={_display_weekday_time(resets)}"
            f"{forecast_note}、稼働中の消費速度={pace_text}{observation}{basis}"
        )


def _codex_reserve(
    metadata: dict[str, Any], *, configured: bool, auto_reset: bool, margin_percent: str, account: str | None
) -> dict[str, Any]:
    """`codex_auto_reset`がONなら取り置きを無効として扱う（`enabled`が偽）。  pyfltr: allow-comment

    `reset_held`は、期間配分の判断が今の週窓のリセット権の温存を選んでいるかを示す。
    """
    enabled = configured and not auto_reset
    observed = codex_reserve.observed(margin_percent=margin_percent)
    held = (
        auto_reset
        and account is not None
        and observed is not None
        and usage_control.reset_held(account.removeprefix("codex:"), observed.resets_at)
    )
    if observed is None:
        contract = str(metadata.get("contract") or "")
        plan = "" if contract.startswith("unknown") else contract
        return {
            "enabled": enabled,
            "auto_reset": auto_reset,
            "plan": plan,
            "threshold": codex_reserve.threshold(plan, margin_percent),
            "configured_threshold": codex_reserve.threshold(plan, margin_percent),
            "used_percent": None,
            "reached": False,
            "reset_held": False,
        }
    return {
        "enabled": enabled,
        "auto_reset": auto_reset,
        "plan": observed.plan,
        "threshold": observed.threshold,
        "configured_threshold": codex_reserve.threshold(observed.plan, margin_percent),
        "used_percent": observed.used_percent,
        "reached": enabled and observed.reached,
        "reset_held": held,
    }


_WAIT_TEXT = {"never": "待たない", "five-hour": "5時間枠の上限だけ待つ", "always": "すべての上限で待つ"}


def limit_policy_line(engine: str) -> str:
    policy, origin = config_resolution.limit_policy_with_origin(engine)
    reserve = "取り置かない" if policy.reserve_percent is None else f"週枠の{policy.reserve_percent}%"
    source = "期間配分の判断" if origin == "decision" else "初回方針"
    if engine == "claude":
        state = read_settings()
        if temporary_settings(state).get(usage_settings.CLAUDE_RESERVE_KEY) == "off":
            reserve = "取り置かない"
            source = f"一時指定、{usage_settings.temporary_deadlines(state)[1]}まで"
        elif origin == "decision":
            source = "期間配分の判断。エージェントが決定。ユーザーの指示は一時指定で優先"
    if engine == "claude":
        # Claudeは週枠を取り置かず、方針は尽きる見込みの保護の有無だけを決める。  pyfltr: allow-comment
        guarded = reserve != "取り置かない"
        reserve = f"取り置かない、尽きる見込みの保護={'有効' if guarded else '無効'}"
    wait = "週次・5時間は別接続がなければ待つ" if engine == "claude" else _WAIT_TEXT[policy.wait]
    return f"{engine.capitalize()} 上限の方針: 上限での待機={wait}、手動利用の取り置き={reserve}（{source}）"


def _threshold_text(state: dict[str, Any]) -> str:
    text = f"{state['threshold']:g}%"
    configured = state.get("configured_threshold")
    if isinstance(configured, (int, float)) and configured != state["threshold"]:
        text += f"（週の経過で余裕幅を減らす前は{configured:g}%）"
    return text


def dispatch(
    args: argparse.Namespace,
    *,
    resolve: Callable[..., str],
    refresh: Callable[..., None] | None,
) -> None:
    if args.config_subcommand == "usage" and args.removed_allocation is not None:
        raise ActionableError(
            Check.MISTAKE.explain("期間配分の操作はatk config allocationへ移りました"),
            next_action="読み取りにはatk config allocation snapshotを使い、変更する前にatk config allocation --helpを確認する",
        )
    if args.config_subcommand == "allocation":
        if args.work_revision is not None and (args.action != "claim" or not args.work_revision.strip()):
            raise ActionableError(
                Check.MISTAKE.explain("--work-revisionには配分のclaimで仕事の版を指定してください"),
                next_action="atk config allocation --helpで引数を確認する",
            )
        if args.reset_check and args.action != "claim":
            raise ActionableError(
                Check.MISTAKE.explain("--reset-checkは配分のclaimだけに指定してください"),
                next_action="atk config allocation --helpで引数を確認する",
            )
        if (args.action == "commit") != (args.decision_file is not None):
            raise ActionableError(
                Check.MISTAKE.explain("commitだけに--decision-fileを指定してください"),
                next_action="atk config allocation --helpで引数を確認する",
            )
        try:
            result = usage_control.review(
                args.action, args.decision_file, work_revision=args.work_revision, reset_check=args.reset_check
            )
        except (ValueError, OSError) as error:
            raise ActionableError(
                str(error), next_action="atk config allocation snapshotで前提を確認し、最新のclaimで見直す"
            ) from error
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.config_subcommand == "temporary":
        change = None
        if args.temporary_action == "set":
            change = update_temporary(args.key, args.value, args.until)
        elif args.temporary_action == "clear":
            update_temporary(args.key, None, None)
        state = read_settings()
        effective = temporary_settings()
        temporary = _temporary_view(state)
        if args.json or not is_human_terminal(sys.stdout):
            print(json.dumps({"temporary": temporary, "effective": effective}, ensure_ascii=False))
        elif temporary["values"]:
            if change is not None:
                old_until, affected = change
                print(f"既存の一時指定の期限を変更: {old_until or '明示解除まで'} → {args.until or '明示解除まで'}")
                for key in affected:
                    print(f"  対象: {key}")
            shown = dict(temporary["values"])
            reserve = shown.pop(usage_settings.CLAUDE_RESERVE_KEY, None)
            if shown:
                print(f"一時指定の期限: {temporary['until'] or '明示解除まで'}")
            order = {key: index for index, key in enumerate(config_settings.MUTABLE_KEY_DEFAULTS)}
            for key, value in sorted(shown.items(), key=lambda item: order.get(item[0], len(order))):
                status = "適用期間内" if key in effective else "期限切れ"
                print(f"{key}: {value}（{status}）")
            if reserve is not None:
                reserve_until = temporary[usage_settings.CLAUDE_RESERVE_UNTIL]
                if usage_settings.CLAUDE_RESERVE_KEY in effective:
                    status = "適用期間内"
                elif usage_settings.expired(reserve_until):
                    status = "期限切れ"
                else:
                    status = "指定時とClaudeのアカウントが違うため適用外"
                print(f"{usage_settings.CLAUDE_RESERVE_KEY}: {reserve}（{status}。期限は単独で {reserve_until}）")
        else:
            print("一時指定はない。通常設定を使う。")
        return
    if args.refresh:
        if refresh is None:
            raise ValueError(Check.MISTAKE.explain("利用枠の更新機能が接続されていない"))
        refresh(force=True)
    observed = usage_observation.snapshot(include_history=not args.json)
    visible_windows = profile_windows(observed)
    settings = read_settings()
    metadata = {engine: read_metadata(engine) for engine in ("claude", "codex")}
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
    codex_account = config_resolution.current_account("codex")
    codex_policy = config_resolution.limit_policy("codex")
    reserve = _codex_reserve(
        metadata["codex"],
        configured=codex_policy.reserve_percent is not None,
        auto_reset=resolve("codex_auto_reset", account=codex_account) == "true",
        margin_percent=str(codex_policy.reserve_percent or 0),
        account=codex_account,
    )
    claude_guard = claude_quota_guard.status(
        enabled=config_resolution.claude_reserve_threshold() is not None, include_release_estimate=not args.json
    )
    if not args.json:
        for line in stage_model_lines():
            print(line)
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
                    f"残額=${remaining:.2f}（日曜0:00 JST起点）{_payg_reservation_text(budget)}"
                )
            else:
                print(f"{label}: 禁止（0）")
            if budget.reason:
                print(f"  {budget.reason}")
            for line in payg_share_lines(budget):
                print(f"  {line}")
        for engine in config_resolution.INITIAL_LIMIT_POLICIES:
            print(limit_policy_line(engine))
        count = metadata["codex"].get("reset_available_count")
        count_text = f"{count:g}回" if count is not None else "未取得"
        print(f"Codex リセット権 在庫: {count_text}")
        if reserve["reset_held"]:
            print(
                "Codex リセット権の使用: 期間配分の判断で今の週の期間は温存し、上限に届いても自動では使わない"
                "（週の期間の始め直し、温存をやめる見直し、アカウントの切り替えで解ける）"
            )
        used = reserve["used_percent"]
        print(
            f"Codex 週次の取り置き: 設定={'有効' if reserve['enabled'] else '無効'}、"
            f"プラン={reserve['plan'] or '不明'}、閾値={_threshold_text(reserve)}、"
            f"使用率={'未取得' if used is None else f'{used:g}%'}"
            + (
                "（閾値以上ではCodexのサブスク接続による新規起動と新しいturnを止める"
                f"{'。現在停止中' if reserve['reached'] else ''}。{_OTHER_CANDIDATES}）"
                if reserve["enabled"]
                else "（codex_auto_resetがONのため無効として扱い、利用上限に届いた時にリセット権を使う。温存中の週窓を除く）"
                if reserve["auto_reset"] and codex_policy.reserve_percent is not None
                else "（期間配分の方針が取り置かないため、閾値以上でも止めない）"
            )
        )
        forecast = claude_quota_guard.with_forecast_rate_assumption(
            claude_guard["forecast"], forecast_kind=claude_guard["forecast_kind"]
        )
        release = claude_guard.get("release_estimate")
        stop_text = "現在停止中" if claude_guard["blocked"] else "現在停止していない"
        if release:
            stop_text = f"{stop_text}。{release}"
        print(
            f"Claude 週次のペース保護: 設定={'有効' if claude_guard['enabled'] else '無効'}、見込み={forecast}"
            + (
                "（週次枠は取り置かない。直近の消費速度で次回リセットより前に100%へ達する見込みのときだけ、"
                "従量課金の週予算も工程の候補にある他のエンジンもなければ、着手済みの作業を仕上げる起動を除く新しい起動を後回しにする"
                f"。{stop_text}）"
                if claude_guard["enabled"]
                else "（一時指定でペース保護を解除中）"
                if temporary_settings().get("claude_weekly_reserve") == "off"
                else "（期間配分の方針が保護を使わないため、尽きる見込みでも止めない）"
            )
        )
        for failure in failures:
            print(f"取得失敗: {failure}")
        if failures:
            print("取得失敗の理由を確認し、atk config usage --refreshで再取得する")
        return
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
                "allocation": usage_control.projection(),
                "stage_models": stage_models_view(),
                "temporary": _temporary_view(settings),
                "metadata": _cli_metadata(metadata),
                "refresh_failures": settings.get("refresh_failures", []),
                "running_sessions": running,
                "application_boundary": "稼働中のturnは終了させず、次の新規起動・継続境界で実効候補を適用",
                "payg_budget": {budget.engine: budget.to_json() for budget in budgets},
                "codex_weekly_reserve": reserve,
                "claude_weekly_quota_guard": claude_guard,
            },
            ensure_ascii=False,
        )
    )
