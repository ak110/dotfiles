from __future__ import annotations

import pathlib

from agent_toolkit._atk import config_settings
from agent_toolkit._common import env_values


def path() -> pathlib.Path:
    # 資格情報は共有のリポジトリへ複製せず、ホストの設定ファイルにだけ置く。 pyfltr: allow-comment
    return config_settings.config_file_path()


def save(updates: dict[str, str]) -> bool:
    target = path()
    with config_settings.local_config_lock(target):
        config = config_settings.load_config_strict()
        changed = config | {key: env_values.restore(key, value, str(config.get(key, ""))) for key, value in updates.items()}
        if changed == config:
            return False
        config_settings.write_config_locked(target, changed)
    return True


def reference(key: str) -> str:
    return env_values.reference(path(), key)
