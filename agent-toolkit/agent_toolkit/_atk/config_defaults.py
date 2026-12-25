from __future__ import annotations

from agent_toolkit._atk import config_settings, config_shared_migration
from agent_toolkit._common import next_action as _next_action
lazy from agent_toolkit._atk import config as _config


class SettingOverriddenError(_next_action.ActionableError):
    pass


def follows_default(key: str) -> bool:
    return (
        key in config_settings.MUTABLE_KEY_DEFAULTS
        and key not in config_settings.ACCOUNT_SETTING_ENGINE
        and key not in _TABLE_SETTING_KEYS
    )


_TABLE_SETTING_KEYS = config_settings.SPLIT_SETTING_KEYS | {"account_settings"}


def partition_default_values(updates: dict[str, str]) -> tuple[dict[str, str], frozenset[str]]:
    """既定値と同じ値を書くと既定値を固定し、後で既定値を変えてもそのホストだけ古い値で動くため、キーを消して既
    定値に従わせる。 pyfltr: allow-comment(判断の理由)
    """
    defaults = frozenset(key for key, value in updates.items() if unsaved_default(key, value))
    return {key: value for key, value in updates.items() if key not in defaults}, defaults


def remove_saved_keys(keys: frozenset[str]) -> bool:
    if not keys:
        return False
    config_settings.load_config_strict()
    changed = False
    shared_keys = keys & config_settings.SHARED_SETTING_KEYS
    if shared_keys and (path := config_shared_migration.shared_write_path()) is not None:
        changed = config_shared_migration.update_shared_settings(
            path, lambda current: {key: value for key, value in current.items() if key not in shared_keys}
        )
    local_path = config_settings.config_file_path()
    with config_settings.local_config_lock(local_path):
        config = config_settings.load_config_strict()
        if keys & config.keys():
            config_settings.write_config_locked(local_path, {key: value for key, value in config.items() if key not in keys})
            changed = True
    return changed


def default_value(key: str) -> str:
    return config_settings.normalize_setting(key, config_settings.mutable_setting_default(key))


def is_default_value(key: str, value: str) -> bool:
    return follows_default(key) and _meaning(key, value) == _meaning(key, default_value(key))


def unsaved_default(key: str, value: str) -> bool:
    return key not in config_settings.SHARED_COPY.keys and is_default_value(key, value)


def _meaning(key: str, value: str) -> object:
    if key == "agents_concurrency":
        return config_settings.parse_agents_concurrency(value)
    if key == "serve_port":
        return int(value)
    if key in config_settings.SERVE_HOSTS_KEYS:
        return config_settings.parse_remote_hosts(value)
    if key == "ops_sources":
        return config_settings.parse_ops_sources(value)
    if key in config_settings.MODEL_DEFAULTS:
        return _config.parse_stage_model_candidates(value)
    return value
