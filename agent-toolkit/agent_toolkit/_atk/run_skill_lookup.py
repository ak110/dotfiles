"""`atk run-skill`の起動前に、指定したスキルが起動先で見つかるかを確かめる。

ホストは無いスキルを指定されても起動して利用枠を消費するため、打ち間違いは起動の前に止める。
名前の解決はホストと同じ置き場所（プロジェクトとユーザーの`skills/`、プラグインの`skills/`）で行い、
無修飾の名前はプラグインのスキル名とも照合する。
置き場所を確かめられないプラグイン（agent-toolkitと同じ階層に無い導入）は、誤って止めないよう判定しない。  pyfltr: allow-comment
"""

from __future__ import annotations

import difflib
import pathlib

from agent_toolkit._common import host_homes, runtime_environment, skill_modes
from agent_toolkit._common.plugin_roots import PluginRootError, sibling_plugin_root

_TOOLKIT_ROOT = pathlib.Path(__file__).resolve().parents[2]
_CUTOFF = 0.8


def unknown_skill(skill: str, repo_root: pathlib.Path) -> tuple[str, str] | None:
    if skill_modes.entry_work(skill) is not None or skill.removeprefix("agent-toolkit:") == skill_modes.ENTRY_SKILL:
        return None
    plugins = _plugin_roots()
    plugin, separator, name = skill.rpartition(":")
    if separator:
        root = plugins.get(plugin)
        if root is None or (root / "skills" / name / "SKILL.md").is_file():
            return None
    local = {name for directory in _local_directories(repo_root) for name in _skill_names(directory)}
    qualified = {f"{plugin}:{name}" for plugin, root in plugins.items() for name in _skill_names(root / "skills")}
    if not separator and (skill in local or skill in {name.partition(":")[2] for name in qualified}):
        return None
    known = local | qualified | {skill_modes.qualified(work) for work in skill_modes.ENTRY_WORKS}
    scores = {name: _similarity(skill, name) for name in known}
    matches = sorted((name for name, score in scores.items() if score >= _CUTOFF), key=lambda name: (-scores[name], name))[:3]
    action = (
        "候補（" + "、".join(f"`{match}`" for match in matches) + "）から選んで再実行する"
        if matches
        else "対象リポジトリの`.claude/skills/`かプラグインの`skills/`にあるスキル名を指定して再実行する"
    )
    return f"スキル`{skill}`が見つからないため起動しなかった", action


def _plugin_roots() -> dict[str, pathlib.Path]:
    roots = {"agent-toolkit": _TOOLKIT_ROOT}
    for directory in sorted(_TOOLKIT_ROOT.parent.iterdir()):
        try:
            root = sibling_plugin_root(directory.name, _TOOLKIT_ROOT) if directory.is_dir() else None
        except PluginRootError, OSError, ValueError:
            root = None
        if root is not None:
            roots.setdefault(directory.name, root)
    return roots


def _local_directories(repo_root: pathlib.Path) -> tuple[pathlib.Path, ...]:
    home = runtime_environment.home()
    return (
        repo_root / ".claude" / "skills",
        repo_root / ".agents" / "skills",
        host_homes.claude_config_dir() / "skills",
        home / ".agents" / "skills",
        host_homes.codex_home() / "skills",
    )


def _skill_names(directory: pathlib.Path) -> set[str]:
    return {path.parent.name for path in directory.glob("*/SKILL.md")} if directory.is_dir() else set()


def _similarity(requested: str, known: str) -> float:
    """プラグイン名を除いたスキル名どうしの近さを返す。

    語順の入れ替え（`session-review`）も近いとみなす。  pyfltr: allow-comment
    """
    first, second = requested.rpartition(":")[2], known.rpartition(":")[2]
    words = "-".join(sorted(first.split("-"))), "-".join(sorted(second.split("-")))
    return max(difflib.SequenceMatcher(None, first, second).ratio(), difflib.SequenceMatcher(None, *words).ratio())
