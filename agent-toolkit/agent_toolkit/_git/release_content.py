"""コミットの数え方（`--no-merges`など）では、競合解消などでマージのコミットだけが持つ内容を見落とし、公開先を開発ブランチへ
戻すだけのマージを未反映として扱う。
そのため内容（ファイル）で判定する。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import pathlib

from agent_toolkit._git import command

_TIMEOUT_SECONDS = 30.0


def _paths(repo: pathlib.Path, *args: str) -> set[str]:
    output = command.query(["diff", "--name-only", "--no-renames", "-z", *args], repo, timeout=_TIMEOUT_SECONDS)
    return {path for path in (output or "").split("\0") if path}


def unreleased(repo: pathlib.Path, released: str, candidate: str) -> bool | None:
    differing = _paths(repo, released, candidate)
    if not differing:
        return False
    bases = command.query(["merge-base", "--all", released, candidate], repo, absent=(1,), timeout=_TIMEOUT_SECONDS)
    if not bases:
        return None
    return any(_paths(repo, base, candidate) & differing for base in bases.split())
