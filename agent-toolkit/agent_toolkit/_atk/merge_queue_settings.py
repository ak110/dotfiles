from __future__ import annotations

import pathlib
import tomllib
import typing

from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command

_GIT_SECONDS = 120


class Settings(typing.NamedTuple):
    verification: list[str]
    guide: str
    precheck: tuple[str, ...] = ()
    carry: tuple[str, ...] = ()
    lane_verification: tuple[str, ...] = ()


def settings(tree: pathlib.Path, commit: str) -> Settings | None:
    """候補でなく統合先のコミットから読み、候補が自分の検証を差し替えられないようにする。
    pyfltr: allow-comment(判断の理由)
    """
    if not _git(tree, "ls-tree", commit, "--", "pyproject.toml"):
        return None
    tables = tomllib.loads(_git(tree, "show", f"{commit}:pyproject.toml"))
    table = tables.get("tool", {}).get("agent-toolkit", {}).get("merge-queue")
    if table is None:
        return None
    verification, guide = table.get("verification"), table.get("guide")
    optional = [table.get(name, []) for name in ("precheck", "carry", "lane-verification")]
    if (
        not verification
        or not all(_is_argv(value) for value in (verification, *optional))
        or not isinstance(guide, str)
        or not guide
    ):
        raise ValueError(
            Check.MISTAKE.explain(
                "pyproject.tomlの[tool.agent-toolkit.merge-queue]には、verification（空でないargv配列）とguide（手順書のパス）が要る。"
                "precheck（事前の確認のargv配列）、carry（統合先が進んでも検証の結果を使えるかを判定するargv配列）と"
                "lane-verification（レーンのブランチを渡す前だけ、verificationの代わりに使うargv配列）は省ける"
            )
        )
    return Settings(verification, guide, *(tuple(value) for value in optional))


def _is_argv(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(part, str) and part for part in value)


def _git(tree: pathlib.Path, *argv: str) -> str:
    result = git_command.run(list(argv), tree, capture_output=True, text=True, check=False, timeout=_GIT_SECONDS)
    if result.returncode:
        raise ValueError(f"git {argv[0]}が終了{result.returncode}: {result.stderr.strip()}")
    return result.stdout
