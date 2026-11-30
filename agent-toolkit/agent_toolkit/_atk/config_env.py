from __future__ import annotations

import json
import pathlib
from collections.abc import Callable

from agent_toolkit._atk import config_settings
from agent_toolkit._common import env_values, private_notes, runtime_environment
from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._atk import config_shared_migration, git_sync


def path() -> pathlib.Path:
    return private_notes.default_private_notes(runtime_environment.home()).resolve() / config_settings.SHARED_SETTINGS_FILENAME


def update(transform: Callable[[dict[str, str]], dict[str, str]], keys: set[str], *, allow_offline: bool = False) -> bool:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if git_sync.has_remote(target.parent):
        return config_shared_migration.update_shared_settings(target, transform, touched=keys, allow_offline=allow_offline)
    with config_settings.local_config_lock(target):
        current = config_settings.load_shared_settings(target)
        changed = transform(dict(current))
        if changed == current:
            return False
        atomic_write(target, json.dumps(changed, ensure_ascii=False, indent=2) + "\n", fsync=True)
    return True


def save(updates: dict[str, str]) -> bool:
    def transform(current: dict[str, str]) -> dict[str, str]:
        return current | {key: env_values.restore(key, value, current.get(key, "")) for key, value in updates.items()}

    return update(transform, set(updates))


def reference(key: str) -> str:
    return env_values.reference(path(), key)
