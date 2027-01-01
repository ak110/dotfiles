from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import (
    config_approvals,
    config_descriptions,
    config_resolution,
    config_settings,
    config_stage_models,
    launch_admission_port,
    usage_failures,
)
from agent_toolkit._common import (
    claude_usage_limit,
    codex_fast_mode,
    display_time,
    payg_budget,
    payg_spending,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.usage_observation import DisplayWindow, NormalizedWindow, StoredWindow
from agent_toolkit._common.usage_settings import deadline, read_metadata, read_settings, settings_path, temporary_settings


def _payg_reservation_text(budget: payg_budget.PaygBudgetStatus) -> str:
    try:
        reserved = payg_spending.default().reserved_usd(budget.engine) + budget.peer_reserved_usd
    except OSError, ValueError:
        return "、未計上の見込み=取得不明"
    available = (
        0.0
        if budget.requires_shared_authority and not budget.wallet_protocol
        else max(0.0, (budget.remaining_usd or 0.0) - reserved - budget.margin_usd)
    )
    return f"、未計上の見込み=${reserved:.2f}、新しい起動に使える額=${available:.2f}"


MODEL_ORDER_POLICY = "上書きのない工程は期間配分の判断に任せ、判断がなければ移行時の初回候補を使う。"


class ExcludedCandidate(TypedDict):
    candidate: str
    reason: str
    retry_at: float | None


class ResolvedStage(TypedDict):
    stage: str
    candidates: str
    origin: str
    next: NotRequired[str | None]
    excluded: NotRequired[list[ExcludedCandidate]]
    admission_error: NotRequired[str]


class FailedStage(TypedDict):
    stage: str
    candidates: None
    origin: None
    error: str


type StageView = ResolvedStage | FailedStage


class TemporaryView(TypedDict):
    values: dict[str, str] | None
    until: object
    claude_weekly_reserve_until: object


class ResetAccount(TypedDict):
    account: str | None
    plan: str | None


class ResetEditor(TypedDict):
    accounts: dict[str, ResetAccount]
    codex_weekly: object
    refresh_failed: bool
    failed_engines: list[str]
    windows: list[DisplayWindow]


class AccountSetting(TypedDict):
    key: str
    value: str
    origin: Literal["account", "default"]
    choices: list[str]
    description: str
    format: str


class DisplayAccount(TypedDict):
    key: str | None


class UsageDisplay(TypedDict):
    windows: list[dict[str, Any]]
    metadata: dict[str, dict[str, Any]]
    accounts: dict[str, DisplayAccount]
    report_fetch: dict[str, Any] | None
    account_settings: dict[str, list[AccountSetting]]
    last_refresh_at: NotRequired[float | None]
    refresh_failures: NotRequired[list[str]]
    refresh_failure_details: NotRequired[list[usage_failures.Failure]]
    refresh_due: NotRequired[bool]


class CodexReserve(TypedDict):
    enabled: bool
    auto_reset: bool
    plan: str
    threshold: float
    configured_threshold: float
    used_percent: float | None
    reset_held: bool


def _candidate_text(candidate: tuple[str, str, str]) -> str:
    engine, model, effort = candidate
    return ":".join(part for part in (engine, model) if part) + (f"/{effort}" if effort else "")


def _with_admissions(row: ResolvedStage) -> ResolvedStage:
    launch_admission = launch_admission_port.admissions()

    try:
        admissions = launch_admission.evaluate(row["stage"])
    except (OSError, ValueError, RuntimeError, ActionableError) as error:
        return {**row, "admission_error": str(error)}
    excluded: list[ExcludedCandidate] = [
        {
            "candidate": _candidate_text(item.candidate),
            "reason": item.reason or "",
            "retry_at": None if item.retry_at is None else item.retry_at.timestamp(),
        }
        for item in admissions
        if item.blocked is not None
    ]
    chosen = launch_admission.next_candidate(admissions)
    following = (
        None if chosen is None else _candidate_text(chosen.candidate) + ("（従量課金）" if chosen.payment == "only" else "")
    )
    return {**row, "next": following, "excluded": excluded}


def stage_models_view(*, admissions: bool = True) -> list[StageView]:
    rows: list[StageView] = []
    for stage in config_settings.MODEL_TYPES:
        try:
            candidates, origin = config_resolution.stage_model_candidates(stage)
        except ValueError as error:
            rows.append({"stage": stage, "candidates": None, "origin": None, "error": str(error)})
            continue
        row: ResolvedStage = {"stage": stage, "candidates": candidates, "origin": origin}
        rows.append(_with_admissions(row) if admissions else row)
    return rows


def startable(stage: str) -> bool | None:
    try:
        candidates, origin = config_resolution.stage_model_candidates(stage)
    except ValueError:
        return None
    row = _with_admissions({"stage": stage, "candidates": candidates, "origin": origin})
    return None if "admission_error" in row else row.get("next") is not None


def stage_model_lines() -> list[str]:
    return [MODEL_ORDER_POLICY, *_stage_lines(stage_models_view())]


def blocked_stage_lines() -> list[str]:
    return _stage_lines([row for row in stage_models_view() if row.get("next") is None])


def _stage_lines(rows: list[StageView]) -> list[str]:
    lines: list[str] = []
    for row in rows:
        if "error" in row:
            lines.append(f"{row['stage']}: 取得不可（{row['error']}）")
            continue
        lines.append(f"{row['stage']}: {row['candidates']}（出所: {config_resolution.STAGE_ORIGINS[row['origin']]}）")
        launch = "オーケストレーターの起動" if row["stage"] == "orchestrate" else "新しい作業の起動"
        if "admission_error" in row:
            lines.append(f"  {launch}: 判定できない（{row['admission_error']}）")
            continue
        following = row.get("next")
        lines.append(f"  {launch}: {following or 'どの候補も今は起動できない'}")
        for item in row.get("excluded", []):
            retry = item["retry_at"]
            until = "" if retry is None else f"、見直し {display_time.format_display_time(retry)}"
            lines.append(f"  外れる候補: {item['candidate']}（{item['reason']}{until}）")
    return lines


def allowed_temporary_key(key: str) -> bool:
    return key in usage_settings.TEMPORARY_KEYS


def _claude_account(state: dict[str, Any]) -> str:
    account = state.get("metadata", {}).get(f"{usage_settings.context_id()}:claude", {}).get("account")
    if not account:
        raise ActionableError("Claudeの対象アカウントが不明", next_action="atk config usage --refreshで確認する")
    return account


def _temporary_view(state: dict[str, Any], *, active_only: bool = False) -> TemporaryView:
    values = temporary_settings(state) if active_only else usage_settings.temporary_values(state)
    until, reserve_until = usage_settings.temporary_deadlines(state)
    if active_only:
        if not values.keys() - {usage_settings.CLAUDE_RESERVE_KEY}:
            until = None
        if usage_settings.CLAUDE_RESERVE_KEY not in values:
            reserve_until = None
    return {"values": values or None, "until": until, usage_settings.CLAUDE_RESERVE_UNTIL: reserve_until}


def validate_temporary(key: str | None, value: str | None, until: str | None, *, settings_form: bool = False) -> None:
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
                if settings_form:
                    raise
                raise ActionableError(
                    Check.MISTAKE.explain(f"{key}の一時指定値が不正: {error}"),
                    next_action=for_error(error, known=f"値を直して `atk config temporary set {key} <VALUE>` を再実行する"),
                ) from error
    if until is not None:
        try:
            past = usage_settings.expired(until)
        except ValueError as error:
            if settings_form:
                raise ValueError("一時指定の期限は、2030-01-01T12:00:00+09:00のように時差付きの日時で指定する") from error
            raise ActionableError(
                Check.MISTAKE.explain("一時指定の期限は時差付きISO 8601の日時で指定する"),
                next_action=for_error(
                    error, known="例: --until 2030-01-01T12:00:00+09:00 を付けて `atk config temporary set` を再実行する"
                ),
            ) from error
        if past:
            if settings_form:
                raise ValueError("一時指定の期限が過ぎている。今より後の日時を指定する")
            raise ActionableError(
                Check.MISTAKE.explain(f"一時指定の期限が過ぎている: {until}"),
                next_action="今より後の日時を --until へ指定して `atk config temporary set` を再実行する",
            )


def editable_state(state: dict[str, Any]) -> dict[str, Any]:
    values = state.get("values")
    if not isinstance(values, dict):
        return state
    return {**state, "values": {key: config_settings.editable_text(value) for key, value in values.items()}}


def temporary_for_edit(state: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    errors = {}
    clean = dict(state)
    for name in ("until", usage_settings.CLAUDE_RESERVE_UNTIL):
        value = state.get(name)
        if value is None:
            continue
        try:
            if not isinstance(value, str):
                raise ValueError
            deadline(value)
        except ValueError:
            errors[name] = f"{name}（{value}）が時差付きの日時ではありません。"
            clean.pop(name)
    values = temporary_settings(clean)
    release = usage_settings.claude_reserve_release(state)
    if release and any(release["until"] == state[name] for name in errors):
        values[usage_settings.CLAUDE_RESERVE_KEY] = "off"
    return values, errors


def update_temporary(
    key: str | None,
    value: str | None,
    until: str | None,
    *,
    keep_until: bool = False,
    approved_budgets: config_approvals.BudgetApproval | None = None,
    settings_form: bool = False,
    check_current: Callable[[dict[str, str], object, object], None] | None = None,
    settle_until: Callable[[Mapping[str, str], str | None], str] | None = None,
) -> tuple[str | None, tuple[str, ...]] | None:
    validate_temporary(key, value, until, settings_form=settings_form)
    if key is not None and value is not None:
        config_stage_models.check_new_candidates(key, value, temporary=True)
    changed_deadline = None
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            original = read_settings()
            state = editable_state(original) if settings_form else original
            values: dict[str, str] = {}
            errors: dict[str, str] = {}
            shared_until = release = None
            if settings_form:
                values, errors = temporary_for_edit(state)
                shared_until, reserve_until = usage_settings.temporary_deadlines(state)
                if check_current is not None:
                    check_current(values, shared_until, reserve_until)
                if "until" in errors and value is not None and (not until or (values and key not in values)):
                    raise ValueError(errors["until"])
            if key is None:
                values = {}
            else:
                if not settings_form:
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
                if settle_until is not None:
                    until = settle_until(values, shared_until)
                old_time = (
                    deadline(shared_until) if isinstance(shared_until, str) and others and "until" not in errors else None
                )
                new_time = deadline(until) if until is not None else None
                if others and old_time != new_time:
                    if approved_budgets is not None:
                        approved_budgets.check(values, others, shared_until)
                    changed_deadline = (shared_until, others)
                values[key] = config_settings.normalize_setting(key, value)
                shared_until = until
            for name in ("values", "until", "reserve_account", usage_settings.CLAUDE_RESERVE_UNTIL):
                state.pop(name, None)
            if values:
                retained = {
                    name: original["values"][name] for name in values if isinstance(values[name], config_settings.InvalidText)
                }
                state.update(values=values | retained, until=shared_until)
            if release is not None:
                state.update({usage_settings.CLAUDE_RESERVE_UNTIL: release["until"], "reserve_account": release["account"]})
            atomic_write(path, json.dumps(state, ensure_ascii=False) + "\n")
        finally:
            release_lock(lock)
    return changed_deadline


class WindowSource(TypedDict):
    windows: list[StoredWindow]


def profile_windows(observed: WindowSource) -> list[StoredWindow]:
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


def cli_windows(windows: Sequence[StoredWindow]) -> list[dict[str, Any]]:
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


def normalized_window(original: StoredWindow) -> NormalizedWindow:
    window: NormalizedWindow = {**original}
    if window["engine"] != "claude":
        return window
    kind, scope = claude_usage_limit.report_window(window["window_id"], window["scope"])
    window.update(
        window_id=kind,
        scope=scope,
        aliases=sorted({original["window_id"], original["scope"], kind, scope}),
        duration_seconds=usage_forecast.known_window_duration_seconds(kind),
    )
    return window


def report_window_keys(windows: list[usage_observation.QuotaWindow]) -> list[list[str]]:
    keys = {_display_key(normalized_window(usage_observation.stored_window(window)))[1:] for window in windows}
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


def drop_missing_from_report(windows: list[DisplayWindow], fetch: dict[str, Any] | None) -> list[DisplayWindow]:
    if fetch is None:
        return windows
    reported = {tuple(key) for key in fetch["windows"] if isinstance(key, list)}
    return [
        window
        for window in windows
        if window["engine"] != "claude" or window["observed_at"] >= fetch["at"] or _display_key(window)[1:] in reported
    ]


def display_windows(windows: Sequence[StoredWindow], history: Sequence[StoredWindow] | None = None) -> list[DisplayWindow]:
    grouped: dict[tuple[str, str, str], list[NormalizedWindow]] = {}
    for original in windows:
        window = normalized_window(original)
        grouped.setdefault(_display_key(window), []).append(window)

    visible: list[DisplayWindow] = []
    for observations in grouped.values():
        ordered = sorted(observations, key=lambda window: window["observed_at"], reverse=True)
        latest: DisplayWindow = {**ordered[0], "usage_observed_at": ordered[0]["observed_at"]}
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

    def order(window: DisplayWindow) -> tuple[str, str, float, str]:
        engine, kind, scope = _display_key(window)
        group = scope if engine == "claude" and kind == "weekly_scoped" else ""
        if engine == "codex" and (name := window.get("limit_name")) and name != kind:
            group = name
        return engine, group, -(window["duration_seconds"] or 0), kind

    return sorted(visible, key=order)


def reset_editor_snapshot(windows: list[StoredWindow], history: Sequence[StoredWindow], state: dict[str, Any]) -> ResetEditor:
    claude = read_metadata("claude")
    codex = read_metadata("codex")
    failures = usage_failures.received(state) if state.get("refresh_context") == usage_settings.context_id() else []
    return {
        "accounts": {
            "claude": {"account": claude.get("account"), "plan": claude.get("contract")},
            "codex": {"account": codex.get("permission_account"), "plan": codex.get("contract")},
        },
        "codex_weekly": codex.get("weekly_window"),
        "refresh_failed": bool(failures),
        "failed_engines": [
            engine for engine in ("codex", "claude") if any(failure["engine"] == engine for failure in failures)
        ],
        "windows": display_windows(windows, history),
    }


USAGE_WINDOW_FIELDS = (
    "engine",
    "window_id",
    "used_percent",
    "resets_at",
    "started_at",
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
    prefix = f"アカウント{budget.account}"
    lines = []
    if budget.shared_hosts:
        lines.append(f"{prefix}: {'・'.join(budget.shared_hosts)}の使用額を合算")
    for host, fetched_at in budget.stale_hosts:
        at = display_time.format_display_time(fetched_at)
        lines.append(f"{prefix}: {host}は確認不能（最終取得 {at}）。最後に取得した使用額で合算")
    if budget.missing_hosts:
        lines.append(f"{prefix}: {'・'.join(budget.missing_hosts)}の使用額を取得できないため、合計に含めていません。")
    return lines


def _account_key(engine: str, value: object) -> str | None:
    if not isinstance(value, str) or not value or value.startswith("unknown"):
        return None
    return hashlib.sha256(f"{engine}:{value}".encode()).hexdigest()


def _display_account(engine: str, profile: dict[str, Any]) -> str | None:
    return config_settings.account_identifier(engine, profile.get("account_key" if engine == "claude" else "account"))


def account_display_key(engine: str) -> str | None:
    profile = read_metadata(engine)
    return _account_key(engine, profile.get("account_key" if engine == "claude" else "account"))


def _setting_origin(key: str, account: str) -> Literal["account", "default"]:
    return "account" if key in config_settings.account_row(account) else "default"


def fast_start_snapshot() -> dict[str, str] | None:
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
        start["speed"] = "高速・同額期間" if decision.tier == "priority" else "通常"
    return start


def account_settings_view(profiles: dict[str, dict[str, Any]]) -> dict[str, list[AccountSetting]]:
    view: dict[str, list[AccountSetting]] = {}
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
                "description": config_descriptions.setting_description(key),
                "format": config_descriptions.setting_format(key),
            }
            for key in keys
        ]
    return view


def _display_window(window: DisplayWindow) -> dict[str, Any]:
    fields: Mapping[str, Any] = window
    return {key: fields[key] for key in USAGE_WINDOW_FIELDS if key in fields}


def usage_display_snapshot(
    observed: usage_observation.Snapshot, state: dict[str, Any], *, include_accounts: bool = True
) -> UsageDisplay:
    profiles = {engine: read_metadata(engine) for engine in USAGE_METADATA_FIELDS}
    observed_windows = [window for window in profile_windows(observed) if window["engine"] in USAGE_METADATA_FIELDS]
    windows = display_windows(observed_windows, observed.get("history"))
    claude_account = profiles["claude"].get("account")
    result: UsageDisplay = {
        "windows": [_display_window(window) for window in windows],
        "metadata": {
            engine: {key: profiles[engine][key] for key in fields if key in profiles[engine]}
            for engine, fields in USAGE_METADATA_FIELDS.items()
        },
        "accounts": {
            "claude": {"key": _account_key("claude", profiles["claude"].get("account_key")) if claude_account else None},
            "codex": {"key": _account_key("codex", profiles["codex"].get("account"))},
        },
        "report_fetch": report_fetch(claude_account),
        "account_settings": account_settings_view(profiles) if include_accounts else {},
    }
    if state.get("refresh_context") == usage_settings.context_id():
        result["last_refresh_at"] = state.get("last_refresh_at")
        failures = usage_failures.fields(usage_failures.received(state))
        result["refresh_failures"] = failures["refresh_failures"]
        result["refresh_failure_details"] = failures["refresh_failure_details"]
    return result


def _display_key(window: StoredWindow) -> tuple[str, str, str]:
    return window["engine"], window["window_id"], window["scope"]
