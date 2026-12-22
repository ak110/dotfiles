"""役割が宣言したスキルだけを委譲先の一覧に残すための、Claude Codeへ渡すスキル名を集める。  pyfltr: allow-comment"""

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
"""スキルを宣言した役割の起動から定義ごと外すツール。過去14日のレーン363件での使用は計3件だった。  pyfltr: allow-comment"""

_OWN_PLUGINS = frozenset({"agent-toolkit", "agent-basics"})
_FRONTMATTER_NAME = re.compile(r"^name:[ \t]*([\"']?)(.+?)\1[ \t]*$", re.MULTILINE)
# Claude Agent SDKは次の文字を含む名前を起動時に拒否する。  pyfltr: allow-comment
_UNSAFE_NAME = re.compile(r"[(),\\\x00-\x1f\x7f-\x9f\ufeff\ud800-\udfff]|^[/ ]|[ *]$")


def role_skills(launch_prompt: str) -> tuple[str, ...] | None:
    """起動本文の役割が宣言したスキルを返す。役割の起動でない時と、宣言を読めない時は`None`とする。  pyfltr: allow-comment

    再開と交代でも同じ起動本文を渡すため、登録簿に別の欄を持たない。
    起動時の配布物は回収されることがあるので、今のサーバーが持つ同名の役割文書を先に読む。
    """
    original = task_documents.launched_task_document(launch_prompt)
    if original is None:
        return None
    current = task_documents.find_role_document(plugin_roots.SERVER_PLUGIN_ROOT, original.name) or original
    declaration = task_documents.read_declaration(current)
    return declaration.skills if isinstance(declaration, task_documents.TaskDocumentDeclaration) else None


def listed_skills(declared: tuple[str, ...], cwd: str) -> list[str] | None:
    """宣言したスキルに、プロジェクト・ユーザー・ほかのプラグインの全スキルを加えて返す。  pyfltr: allow-comment

    一覧に無い名前は担当から見えなくなるため、名前を集めきれない時は`None`を返して絞らない。
    """
    try:
        names = {*declared, *_local_names(cwd), *_plugin_names()}
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError) as error:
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
    """`commands`のMarkdownは、下位のディレクトリを`:`でつないだ名前のスキルとして一覧に載る。  pyfltr: allow-comment"""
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
    """導入済みの全プラグインのスキル名を返す。  pyfltr: allow-comment

    無効なプラグインの名前は、一致する対象がなく影響しない。
    """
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
