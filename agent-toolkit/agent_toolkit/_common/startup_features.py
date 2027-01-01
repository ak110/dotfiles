import contextlib
import contextvars
from collections.abc import Generator
from typing import Any, Literal

type StartupProfile = Literal["lightweight", "default", "full"]
_REQUESTED: contextvars.ContextVar[StartupProfile | None] = contextvars.ContextVar("startup_profile", default=None)

CODEX_DISABLED = (
    "apps",
    "remote_plugin",
    "image_generation",
    "skill_mcp_dependency_install",
    "plugin_sharing",
    "skill_search",
)

# 委譲先ごとに常駐するnpmとnodeの3プロセス（約65MB）を`full`以外では起動しない。 pyfltr: allow-comment(判断の理由)
PLAYWRIGHT_PLUGIN = "playwright@claude-plugins-official"
CLAUDE_PLUGIN_SETTINGS: dict[str, object] = {"enabledPlugins": {PLAYWRIGHT_PLUGIN: False}}

CLAUDE_SETTINGS: dict[str, object] = {
    "syncClaudeAiPlugins": False,
    "syncClaudeAiSkills": False,
    "disableClaudeAiConnectors": True,
    "includeGitInstructions": False,
    **CLAUDE_PLUGIN_SETTINGS,
}


def codex_arguments() -> list[str]:
    return [argument for feature in CODEX_DISABLED for argument in ("--disable", feature)]


def codex_thread_config(params: dict[str, Any], *, delegated: bool = False) -> dict[str, Any]:
    config = params.get("config") or {}
    if delegated:
        config = {**config, "agents": {**(config.get("agents") or {}), "enabled": False}}
    return {
        **params,
        "config": {**config, "features": {**(config.get("features") or {}), **dict.fromkeys(CODEX_DISABLED, False)}},
    }


@contextlib.contextmanager
def selection(profile: StartupProfile | None) -> Generator[None]:
    with _REQUESTED.set(profile):
        yield


def requested() -> StartupProfile | None:
    return _REQUESTED.get()


def effective(launch_kind: str, requested_profile: StartupProfile | None = None) -> StartupProfile:
    profile = requested_profile or requested()
    lightweight_allowed = launch_kind in {"explore", "shell", "write"}
    if profile == "lightweight" and not lightweight_allowed:
        raise ValueError("lightweightは探索・書込・定型実行に限る。defaultかfullを指定する")
    return profile or ("lightweight" if lightweight_allowed else "default")
