"""保存した値が実効値になったかを確かめ、一時指定・環境変数などの優先元を示す。  pyfltr: allow-comment"""

from __future__ import annotations

from typing import Any

from agent_toolkit._atk import config_defaults
from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk.config_resolution import mutable_setting_source, resolve_mutable_setting
from agent_toolkit._common import env_values, runtime_environment, usage_settings


def verify_saved_setting(key: str, value: str, *, account: str | None = None) -> None:
    if config_defaults.is_default_value(key, value):
        value = config_defaults.default_value(key)
    effective = resolve_mutable_setting(key, account=account)
    if key in env_values.SECRET_LINE_KEYS:
        saved = _config_settings.local_setting_strings(_config_settings.load_config_strict()).get(key, "")
        expected = env_values.restore(key, value, saved)
        if env_values.parse_setting(key, effective) == env_values.parse_setting(key, expected):
            return
    if effective == value:
        return
    local = _config_settings.load_config()
    path = _config_settings.shared_settings_path()
    shared = _config_settings.load_shared_settings(path) if path is not None else {}
    source = mutable_source(key, local, shared, usage_settings.temporary_settings())
    if source == "一時指定":
        next_action = f"atk config temporary clear {key}で一時指定を解除して、atk config get {key}で確かめる"
    elif source.startswith(_config_settings.CONFIG_ENV_PREFIX):
        next_action = f"環境変数{source}を解除し、atk config get {key}で確かめる"
    else:
        next_action = f"atk config snapshotで設定元を確認し、atk config get {key}で現在値を確かめる"
    raise config_defaults.SettingOverriddenError(
        f"{key}の指定値は保存済みだが、実効値は別の設定を優先している: {source}", next_action=next_action
    )


def mutable_source(key: str, local: dict[str, Any], shared: dict[str, str], temporary: dict[str, str]) -> str:
    if key in _config_settings.SAVED_ONLY_KEYS:
        return mutable_setting_source(key, environment_source="", temporary={}, local=local, shared=shared)
    env = _config_settings.config_env_name(key)
    source = env if runtime_environment.environment().get(env) else ""
    return mutable_setting_source(key, environment_source=source, temporary=temporary, local=local, shared=shared)


def override_note(key: str) -> str:
    """保存値を外しても一時指定・環境変数が実効値を決めているときに、その優先元を示す文を返す。  pyfltr: allow-comment"""
    path = _config_settings.shared_settings_path()
    shared = _config_settings.load_shared_settings(path) if path is not None else {}
    source = mutable_source(key, _config_settings.load_config(), shared, usage_settings.temporary_settings())
    if source != "一時指定" and not source.startswith(_config_settings.CONFIG_ENV_PREFIX):
        return ""
    return f"。実効値は{source}が優先しており、解除するまで既定値の変更に従わない"
