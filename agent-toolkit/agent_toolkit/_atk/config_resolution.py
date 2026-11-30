from __future__ import annotations

from collections.abc import Mapping

from agent_toolkit._atk import config_settings
from agent_toolkit._common import (
    env_values,
    payg_budget,
    runtime_environment,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.usage_settings import temporary_settings

ORCHESTRATOR_HIGH_UTILIZATION_THRESHOLD = 90.0


def payg_budget_status(*, include_usage_when_disabled: bool = False) -> payg_budget.PaygBudgetStatus:
    raw_budget = resolve_mutable_setting("payg_weekly_budget_usd")
    codex_payg = resolve_mutable_setting("codex_payg_provider")
    return payg_budget.check_payg_budget(
        raw_budget,
        codex_payg_provider=codex_payg,
        include_usage_when_disabled=include_usage_when_disabled,
    )


def _orchestrator_weekly_high_utilization(engine: str) -> bool:
    try:
        observed = usage_observation.snapshot(include_history=False)
        profile = usage_settings.read_metadata(engine)
    except OSError, ValueError:
        return False
    window = (
        usage_forecast.claude_weekly_window(observed, profile)
        if engine == "claude"
        else usage_forecast.codex_weekly_window(observed, profile)
    )
    return usage_forecast.is_high_utilization(window, threshold=ORCHESTRATOR_HIGH_UTILIZATION_THRESHOLD)


def connection_order(
    engine: str,
    role: str,
    *,
    orchestrator_prefer_payg: bool | None = None,
) -> tuple[str, ...]:
    if engine not in {"claude", "codex"}:
        raise KeyError(engine)
    budget = payg_budget_status()
    if role == "orchestrator":
        prefer_payg = budget.allowed and (
            _orchestrator_weekly_high_utilization(engine) if orchestrator_prefer_payg is None else orchestrator_prefer_payg
        )
        if prefer_payg:
            return ("payg", "subscription", "credits") if engine == "codex" else ("payg", "subscription")
        base: tuple[str, ...] = ("subscription", "credits") if engine == "codex" else ("subscription",)
        return (*base, "payg") if budget.allowed else base
    base = ("credits", "subscription")
    return (*base, "payg") if budget.allowed else base


def connections_configured(engine: str) -> bool:
    if engine == "claude":
        keys = ("claude_credits_env", "claude_payg_env")
    elif engine == "codex":
        keys = ("codex_credits_provider", "codex_payg_provider")
    else:
        raise KeyError(engine)
    stored = config_settings.load_config()
    if (path := config_settings.shared_settings_path()) is not None:
        stored = config_settings.load_shared_settings(path) | stored
    return any(
        bool(runtime_environment.environment().get(config_settings.config_env_name(key), "") or stored.get(key)) for key in keys
    )


def mutable_setting_source(
    key: str,
    *,
    environment_source: str,
    temporary: Mapping[str, object],
    local: Mapping[str, object],
    shared: Mapping[str, object],
    shared_target: bool,
) -> str:
    if environment_source:
        return environment_source
    if key in temporary:
        return "一時指定"
    if key in local:
        return "保存値"
    if key in shared:
        return "共有"
    del shared_target
    return "省略時の値"


def resolve_mutable_setting(
    key: str,
    *,
    fallback: str | None = None,
    read_only: bool = False,
    local: Mapping[str, str] | None = None,
    local_error: ValueError | None = None,
    shared: Mapping[str, str] | None = None,
    temporary: Mapping[str, str] | None = None,
) -> str:
    del read_only
    if key not in config_settings.MUTABLE_KEY_DEFAULTS:
        raise KeyError(key)
    env_name = config_settings.config_env_name(key)
    env_value = runtime_environment.environment().get(env_name, "")
    value = (
        None
        if key in config_settings.AUTO_RESET_KEYS
        else (env_value or (temporary_settings() if temporary is None else temporary).get(key))
    )
    if value is None:
        if local_error is not None:
            raise local_error
        value = config_settings.raw_mutable_setting(key, fallback=fallback, local=local, shared=shared)
    try:
        config_settings.validate_mutable_setting(key, value)
    except ValueError as error:
        source = f"環境変数{env_name}" if env_value else f"設定キー{key}"
        next_action = (
            f"環境変数{env_name}を受理可能書式の値へ直すか解除して再実行する"
            if env_value
            else f"`atk config set {key} <VALUE>`で受理可能書式の値へ直して再実行する"
        )
        displayed = "[REDACTED]" if key in env_values.SETTING_FILES else value
        raise ActionableError(f"{source}の値が不正です（値: {displayed}）。{error}", next_action=next_action) from error
    return config_settings.normalize_setting(key, value)
