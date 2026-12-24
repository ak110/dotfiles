from __future__ import annotations

import pathlib
from collections.abc import Mapping

from agent_toolkit._common import runtime_environment, storage_locations

CLAUDE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"

CODEX_HOME_ENV = "CODEX_HOME"


def claude_config_dir(environ: Mapping[str, str] | None = None, *, home: pathlib.Path | None = None) -> pathlib.Path:
    """Function hooks module（`agent-toolkit/hooks/session_exit.ts`）の`exitStatePath`も同じ規則で解決する。
    pyfltr: allow-comment(連動先)
    """
    value = (runtime_environment.environment() if environ is None else environ).get(CLAUDE_CONFIG_DIR_ENV)
    if value and pathlib.Path(value).is_absolute():
        return pathlib.Path(value)
    return (storage_locations.home() if home is None else home) / ".claude"


def codex_home(environ: Mapping[str, str] | None = None) -> pathlib.Path:
    value = (runtime_environment.environment() if environ is None else environ).get(CODEX_HOME_ENV)
    if value:
        return pathlib.Path(value)
    return storage_locations.home() / ".codex"


def commit_hook_directory(home: pathlib.Path, host: str) -> pathlib.Path:
    return home / ".local" / "share" / "agent-toolkit" / "git-hooks" / host
