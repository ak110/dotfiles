"""既定値と同じ値を保存せず、保存値を消して既定値へ戻す判定と削除を持つ。  pyfltr: allow-comment"""

from __future__ import annotations

from agent_toolkit._atk import config_settings, config_shared_migration
from agent_toolkit._common import next_action as _next_action
lazy from agent_toolkit._atk import config as _config


class SettingOverriddenError(_next_action.ActionableError):
    """保存は済んだが、一時指定・環境変数などが優先して実効値が指定値にならない。

    CLIの`set`はこの例外で終了2を返す。設定画面は保存の結果と実効値の差を分け、保存を成功として扱い、優先元を行の注記に任せる。
    pyfltr: allow-comment
    """


def follows_default(key: str) -> bool:
    """既定値と同じ値を保存せず、`--clear`で既定値へ戻せるキーかを返す。

    アカウントごとの設定は端末の値を持たない。表を持つ設定は既定値が空の表であり、戻すとすべての行を消すため除く。
    pyfltr: allow-comment
    """
    return (
        key in config_settings.MUTABLE_KEY_DEFAULTS
        and key not in config_settings.ACCOUNT_SETTING_ENGINE
        and key not in _TABLE_SETTING_KEYS
    )


_TABLE_SETTING_KEYS = config_settings.SPLIT_SETTING_KEYS | {"account_settings"}


def partition_default_values(updates: dict[str, str]) -> tuple[dict[str, str], frozenset[str]]:
    """正規化済みの更新を、書き込む値と既定値と同じ値のキーへ分ける。

    既定値と同じ値を書くと既定値を固定し、後で既定値を変えてもそのホストだけ古い値で動くため、キーを消して既定値に従わせる。
    pyfltr: allow-comment
    """
    defaults = frozenset(key for key, value in updates.items() if is_default_value(key, value))
    return {key: value for key, value in updates.items() if key not in defaults}, defaults


def remove_saved_keys(keys: frozenset[str]) -> bool:
    """端末の設定ファイルと共有設定からキーを消し、保存内容が変わったかを返す。  pyfltr: allow-comment"""
    if not keys:
        return False
    # 端末の設定が壊れていれば、共有設定を変える前に失敗させ、他の端末へ変更を及ぼさない。  pyfltr: allow-comment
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
    """検証済みの値が既定値と同じ意味かを、表記の違い（1.50xと1.5xなど）を除いて返す。  pyfltr: allow-comment"""
    return follows_default(key) and _meaning(key, value) == _meaning(key, default_value(key))


def _meaning(key: str, value: str) -> object:
    if key == "agents_concurrency":
        return config_settings.parse_agents_concurrency(value)
    if key in ("serve_port", "progress_report_minutes"):
        return int(value)
    if key in config_settings.SERVE_HOSTS_KEYS:
        return config_settings.parse_remote_hosts(value)
    if key == "ops_sources":
        return config_settings.parse_ops_sources(value)
    if key == "progress_report_argv":
        return config_settings.parse_progress_report_argv(value)
    if key in config_settings.MODEL_DEFAULTS:
        return _config.parse_stage_model_candidates(value)
    return value
