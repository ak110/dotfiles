"""ローカル導入用の配布物を各ホストへ登録する書式と、登録中かの照合を持つ。

照合が登録の書式と食い違うと、使用中の配布物を回収するため、書く側と照合する側は同じ定義を使う。
pyfltr: allow-comment(判断の理由)
"""

import contextlib
from collections.abc import Mapping
from pathlib import Path

from pytools._internal import common

PLUGIN_NAMES = ("agent-toolkit", "agent-basics")
OPENCODE_RULES = "agent-toolkit.md"
OPENCODE_SKILL_OWNER = ".dotfiles-opencode-skill"
ANTIGRAVITY_REGISTRY = "plugins.json"


def opencode_skill_name(plugin: str, skill: str) -> str:
    return f"{plugin}-{skill}"


def opencode_plugin_reference(root: Path, plugin: str) -> str:
    return f"`{(root / plugin).as_posix()}`"


def antigravity_entry(root: Path, include_only: list[str]) -> dict[str, object]:
    return {"path": str(root.resolve()), "include_only": include_only}


def is_registered(target: Path, release: Path) -> bool:
    if target.name == ANTIGRAVITY_REGISTRY:
        return _in_antigravity(target, release)
    if target.name == OPENCODE_RULES:
        return _in_opencode(target, release)
    return True


def _in_antigravity(target: Path, release: Path) -> bool:
    _, settings = common.read_settings(target)
    path = antigravity_entry(release, [])["path"]
    return any(isinstance(item, Mapping) and item.get("path") == path for item in settings.get("entries", []))


def _in_opencode(target: Path, release: Path) -> bool:
    # 中断時は規範と各スキルが別々の配布物を参照しうる。 pyfltr: allow-comment(判断の理由)
    references = [opencode_plugin_reference(release, plugin).encode() for plugin in PLUGIN_NAMES]

    def refers(path: Path) -> bool:
        content = path.read_bytes()
        return any(reference in content for reference in references)

    with contextlib.suppress(FileNotFoundError):
        if refers(target):
            return True
    try:
        skills = list((target.parent / "skills").iterdir())
    except FileNotFoundError:
        return False
    prefixes = tuple(opencode_skill_name(plugin, "") for plugin in PLUGIN_NAMES)
    for skill in skills:
        if not skill.name.startswith(prefixes) or common.is_link_like(skill):
            continue
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            (skill / OPENCODE_SKILL_OWNER).stat()
            if refers(skill / "SKILL.md"):
                return True
    return False
