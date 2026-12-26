"""`VIRTUAL_ENV`だけを取り除くと`PATH`側が残り、解決先は起動元ツールの環境のままになる。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import json
import os
import pathlib
from collections.abc import MutableMapping

INHERITED_VENV_ENV_KEYS: tuple[str, ...] = ("VIRTUAL_ENV",)
PLUGIN_RUNTIME_ENVIRONMENT_KEY = "AGENT_TOOLKIT_RUNTIME_ENVIRONMENT"
CALLER_PROJECT_ENVIRONMENT_KEY = "AGENT_TOOLKIT_CALLER_UV_PROJECT_ENVIRONMENT"
LAUNCH_RESTORE_KEY = "AGENT_TOOLKIT_LAUNCH_RESTORE"

VENV_BIN_DIR_NAMES: tuple[str, ...] = ("bin", "Scripts")


def worker_environment() -> dict[str, str]:
    environment = os.environ.copy()
    previous = environment.get("PYTHONPATH")
    root = str(pathlib.Path(__file__).resolve().parents[2])
    environment["PYTHONPATH"] = root + (os.pathsep + previous if previous else "")
    record_launch_value(environment, "PYTHONPATH", previous)
    return environment


def strip_inherited_venv(env: MutableMapping[str, str]) -> None:
    restore_launch_environment(env)
    runtime = env.pop(PLUGIN_RUNTIME_ENVIRONMENT_KEY, None)
    caller_project = env.pop(CALLER_PROJECT_ENVIRONMENT_KEY, None)
    if runtime and env.get("UV_PROJECT_ENVIRONMENT") == runtime:
        if caller_project is None:
            env.pop("UV_PROJECT_ENVIRONMENT", None)
        else:
            env["UV_PROJECT_ENVIRONMENT"] = caller_project
    venv_roots = [value for key in INHERITED_VENV_ENV_KEYS if (value := env.get(key))]
    for key in INHERITED_VENV_ENV_KEYS:
        env.pop(key, None)
    path_value = env.get("PATH")
    if not venv_roots or path_value is None:
        return
    venv_bin_dirs = {pathlib.Path(root).absolute() / name for root in venv_roots for name in VENV_BIN_DIR_NAMES}
    remaining = [
        entry for entry in path_value.split(os.pathsep) if not entry or pathlib.Path(entry).absolute() not in venv_bin_dirs
    ]
    env["PATH"] = os.pathsep.join(remaining)


def strip_distribution_pythonpath(env: MutableMapping[str, str], *, keep_under: pathlib.Path | None = None) -> None:
    """起動層が記録した値は`restore_launch_environment`が戻すが、呼出元のシェルへ手で入った値は記録に無く、委譲先の会話
    と検証の子へ引き継がれる。
    隠しディレクトリの下にある公開済みのバージョンの置き場や別の作業ツリーは、中にあっても別のバージョンなので外す（2026-12-22、残った旧バージョン
    の`PYTHONPATH`でpost-applyの新旧のコードが混ざった）。 pyfltr: allow-comment(判断の理由)
    """
    value = env.get("PYTHONPATH")
    if value is None:
        return
    kept = [entry for entry in value.split(os.pathsep) if not _foreign_agent_toolkit(entry, keep_under)]
    if any(kept):
        env["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        env.pop("PYTHONPATH")


def _foreign_agent_toolkit(entry: str, keep_under: pathlib.Path | None) -> bool:
    path = pathlib.Path(entry)
    if not entry or not (path / "agent_toolkit" / "__init__.py").is_file():
        return False
    if keep_under is None:
        return True
    resolved, root = path.resolve(), keep_under.resolve()
    return not resolved.is_relative_to(root) or any(part.startswith(".") for part in resolved.relative_to(root).parts)


def record_launch_changes(env: MutableMapping[str, str], caller: MutableMapping[str, str]) -> None:
    env.pop(LAUNCH_RESTORE_KEY, None)
    changes = {
        key: [caller.get(key), value]
        for key, value in env.items()
        if key != "AGENT_TOOLKIT_RUNTIME_DATA" and caller.get(key) != value
    }
    changes.update({key: [value, None] for key, value in caller.items() if key not in env})
    if changes:
        env[LAUNCH_RESTORE_KEY] = json.dumps(changes, ensure_ascii=True, sort_keys=True)


def record_launch_value(env: MutableMapping[str, str], key: str, caller_value: str | None) -> None:
    changes: dict = {}
    if encoded := env.get(LAUNCH_RESTORE_KEY):
        try:
            loaded = json.loads(encoded)
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, dict):
            changes = loaded
    previous = changes.get(key)
    original = previous[0] if isinstance(previous, list) and len(previous) == 2 else caller_value
    changes[key] = [original, env.get(key)]
    env[LAUNCH_RESTORE_KEY] = json.dumps(changes, ensure_ascii=True, sort_keys=True)


def restore_launch_environment(env: MutableMapping[str, str]) -> None:
    encoded = env.pop(LAUNCH_RESTORE_KEY, None)
    if encoded is None:
        return
    try:
        changes = json.loads(encoded)
    except json.JSONDecodeError:
        return
    if not isinstance(changes, dict):
        return
    for key, values in changes.items():
        if not isinstance(key, str) or not isinstance(values, list) or len(values) != 2:
            continue
        caller, launched = values
        if (caller is not None and not isinstance(caller, str)) or (launched is not None and not isinstance(launched, str)):
            continue
        if env.get(key) != launched:
            continue
        if caller is None:
            env.pop(key, None)
        else:
            env[key] = caller
