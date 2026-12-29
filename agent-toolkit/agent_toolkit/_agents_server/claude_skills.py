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
    directory = pathlib.Path(cwd)
    parents = (directory, *directory.parents)
    top = next((index for index, path in enumerate(parents) if (path / ".git").exists()), 0)
    for path in parents[: top + 1]:
        yield from _names_under(path / ".claude")


def _plugin_names() -> Iterator[str]:
    inventory = host_homes.claude_config_dir() / "plugins" / "installed_plugins.json"
    if not inventory.is_file():
        return
    for identifier, entries in json.loads(inventory.read_text(encoding="utf-8"))["plugins"].items():
        plugin = identifier.partition("@")[0]
        if plugin in _OWN_PLUGINS:
            continue
        for root in {pathlib.Path(entry["installPath"]) for entry in entries}:
            for name in _names_under(root):
                yield f"{plugin}:{name}"
