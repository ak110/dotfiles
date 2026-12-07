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

# 画面の確認はPlaywrightのライブラリで行う。  pyfltr: allow-comment
# 委譲先ごとに常駐するnpmとnodeの3プロセス（約65MB）を`full`以外では起動しない。  pyfltr: allow-comment
PLAYWRIGHT_PLUGIN = "playwright@claude-plugins-official"
# `atk run-skill`の起動（WIの投入担当、振り返りなど）も画面を扱わないため、同じ指定を使う。  pyfltr: allow-comment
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


def codex_thread_config(params: dict[str, Any]) -> dict[str, Any]:
    config = params.get("config") or {}
    return {
        **params,
        "config": {**config, "features": {**(config.get("features") or {}), **dict.fromkeys(CODEX_DISABLED, False)}},
    }


@contextlib.contextmanager
def selection(profile: StartupProfile | None) -> Generator[None]:
    """委譲の起動要求ごとに指定を保持し、同時実行に混ぜない。"""
    token = _REQUESTED.set(profile)
    try:
        yield
    finally:
        _REQUESTED.reset(token)


def requested() -> StartupProfile | None:
    return _REQUESTED.get()


def effective(launch_kind: str, requested_profile: StartupProfile | None = None) -> StartupProfile:
    profile = requested_profile or requested()
    lightweight_allowed = launch_kind in {"explore", "shell", "write"}
    if profile == "lightweight" and not lightweight_allowed:
        raise ValueError("lightweightは探索・書込・定型実行に限る。defaultかfullを指定する")
    return profile or ("lightweight" if lightweight_allowed else "default")
