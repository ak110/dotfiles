from __future__ import annotations

import json
import logging
import pathlib
import re
from collections.abc import Iterator

from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._common import host_homes, task_documents

_LOG = logging.getLogger(__name__)

UNUSED_TOOLS = ("ReportFindings", "ScheduleWakeup", "ListAgents")

_OWN_PLUGINS = frozenset({"agent-toolkit", "agent-basics"})
_FRONTMATTER_NAME = re.compile(r"^name:[ \t]*([\"']?)(.+?)\1[ \t]*$", re.MULTILINE)
# Claude Agent SDKは次の文字を含む名前を起動時に拒否する。 pyfltr: allow-comment(外部制約)
_UNSAFE_NAME = re.compile(r"[(),\\\x00-\x1f\x7f-\x9f\ufeff\ud800-\udfff]|^[/ ]|[ *]$")


def role_skills(launch_prompt: str) -> tuple[str, ...] | None:
    return task_documents.declared_role_skills(launch_prompt, plugin_roots.SERVER_PLUGIN_ROOT)


def listed_skills(declared: tuple[str, ...], cwd: str) -> list[str] | None:
    try:
        names = {*declared, *_local_names(cwd), *_plugin_names()}
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, KeyError) as error:
        _LOG.warning("スキル名を集められないため、一覧を絞らずに起動する: %s: %s", type(error).__name__, error)
        return None
    return sorted(name for name in names if not _UNSAFE_NAME.search(name))


def _skill_names(directory: pathlib.Path) -> Iterator[str]:
    if not directory.is_dir():
        return
    for document in directory.glob("*/SKILL.md"):
        yield document.parent.name
        text = document.read_text(encoding="utf-8")
        if text.startswith("---") and (match := _FRONTMATTER_NAME.search(text.split("\n---", 1)[0])):
            yield match[2]


def _command_names(directory: pathlib.Path) -> Iterator[str]:
    if directory.is_dir():
        for document in directory.rglob("*.md"):
            yield ":".join(document.relative_to(directory).with_suffix("").parts)


def _names_under(root: pathlib.Path) -> Iterator[str]:
    yield from _skill_names(root / "skills")
    yield from _command_names(root / "commands")


def _local_names(cwd: str) -> Iterator[str]:
    yield from _names_under(host_homes.claude_config_dir())
    for path in _project_directories(cwd)[0]:
        yield from _names_under(path / ".claude")


def _project_directories(cwd: str) -> tuple[tuple[pathlib.Path, ...], bool]:
    directory = pathlib.Path(cwd)
    parents = (directory, *directory.parents)
    top = next((index for index, path in enumerate(parents) if (path / ".git").exists()), None)
    return parents[: (top or 0) + 1], top is not None


def _plugin_names() -> Iterator[str]:
    for identifier, roots in _plugin_roots():
        plugin = identifier.partition("@")[0]
        if plugin in _OWN_PLUGINS:
            continue
        for root in roots:
            for name in _names_under(root):
                yield f"{plugin}:{name}"


def _plugin_roots() -> Iterator[tuple[str, set[pathlib.Path]]]:
    inventory = host_homes.claude_config_dir() / "plugins" / "installed_plugins.json"
    if not inventory.is_file():
        return
    for identifier, entries in json.loads(inventory.read_text(encoding="utf-8"))["plugins"].items():
        yield identifier, {pathlib.Path(entry["installPath"]) for entry in entries}


def custom_agents_possible(cwd: str, launch_settings: str) -> bool:
    try:
        return _has_custom_agents(cwd, pathlib.Path(launch_settings))
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, KeyError) as error:
        _LOG.warning("エージェント定義の有無を決められないため、Agentを残して起動する: %s: %s", type(error).__name__, error)
        return True


def _has_custom_agents(cwd: str, launch_settings: pathlib.Path) -> bool:
    config = host_homes.claude_config_dir()
    projects = _agent_project_directories(cwd)
    if any(_has_entries(directory / "agents") for directory in (config, *(path / ".claude" for path in projects))):
        return True
    # プロジェクトの設定だけの無効化は、作業場所によって読まれないため使わない。 pyfltr: allow-comment(外部制約)
    common = [_enabled_plugins(path) for path in (config / "settings.json", launch_settings)]
    project = [_enabled_plugins(path / ".claude" / "settings.json") for path in projects]
    for identifier, roots in _plugin_roots():
        disabled = any(values.get(identifier) is False for values in common)
        enabled = any(values.get(identifier) not in (None, False) for values in (*common, *project))
        if (enabled or not disabled) and any(_plugin_has_agents(root) for root in roots):
            return True
    return False


def _agent_project_directories(cwd: str) -> tuple[pathlib.Path, ...]:
    """Claude Codeは、Gitの管理外では全ての親の定義を、worktreeでは主チェックアウトの定義も読む（2.1.358で観測）。
    pyfltr: allow-comment(外部制約)
    """
    directories, in_repository = _project_directories(cwd)
    if not in_repository:
        directory = pathlib.Path(cwd)
        return (directory, *directory.parents)
    top = directories[-1]
    marker = top / ".git"
    if not marker.is_file():
        return directories
    git_directory = top / marker.read_text(encoding="utf-8").removeprefix("gitdir:").strip()
    common = git_directory / "commondir"
    if not common.is_file():
        return directories
    main = (git_directory / common.read_text(encoding="utf-8").strip()).resolve().parent
    return (*directories, *(main / path.relative_to(top) for path in directories))


def _has_entries(directory: pathlib.Path) -> bool:
    try:
        return any(directory.iterdir())
    except FileNotFoundError, NotADirectoryError:
        return False


def _enabled_plugins(path: pathlib.Path) -> dict[str, object]:
    try:
        return dict(json.loads(path.read_text(encoding="utf-8")).get("enabledPlugins", {}))
    except FileNotFoundError, NotADirectoryError:
        return {}


def _plugin_has_agents(root: pathlib.Path) -> bool:
    manifest = root / ".claude-plugin" / "plugin.json"
    declared = json.loads(manifest.read_text(encoding="utf-8")).get("agents") if manifest.is_file() else None
    return bool(declared) or _has_entries(root / "agents")
