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
    verification, guide, precheck = table.get("verification"), table.get("guide"), table.get("precheck", [])
    if (
        not isinstance(verification, list)
        or not verification
        or not all(isinstance(value, str) and value for value in verification)
        or not isinstance(guide, str)
        or not guide
        or not isinstance(precheck, list)
        or not all(isinstance(value, str) and value for value in precheck)
    ):
        raise ValueError(
            Check.MISTAKE.explain(
                "pyproject.tomlの[tool.agent-toolkit.merge-queue]には、verification（空でないargv配列）とguide（手順書のパス）が要る。"
                "precheck（事前の確認のargv配列）は省ける"
            )
        )
    return Settings(verification, guide, tuple(precheck))


def _git(tree: pathlib.Path, *argv: str) -> str:
    result = git_command.run(list(argv), tree, capture_output=True, text=True, check=False, timeout=_GIT_SECONDS)
    if result.returncode:
        raise ValueError(f"git {argv[0]}が終了{result.returncode}: {result.stderr.strip()}")
    return result.stdout
