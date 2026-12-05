"""公開先へ取り込んだ時に、候補の内容が未反映のまま残るかの判定。  pyfltr: allow-comment

常駐スケジューラーの未リリースの観測（`_atk/loop/observe`）とリリース候補の選定（`scripts/release_dotfiles.py`）が使う。
commitの数え方（`--no-merges`など）では、競合解消などでmergeのcommitだけが持つ内容を見落とし、
公開先を開発ブランチへ戻すだけのmergeを未反映に数える。そのため内容（ファイル）で判定する。
"""

from __future__ import annotations

import pathlib

from agent_toolkit._git import command

_TIMEOUT_SECONDS = 30.0


def _paths(repo: pathlib.Path, *args: str) -> set[str] | None:
    output = command.optional_output(["diff", "--name-only", "--no-renames", "-z", *args], repo, timeout=_TIMEOUT_SECONDS)
    return None if output is None else {path for path in output.split("\0") if path}


def unreleased(repo: pathlib.Path, released: str, candidate: str) -> bool | None:
    """`candidate`を`released`へ3-way mergeした時に、`released`と異なる内容が残るかを返す。Gitが失敗すれば`None`。

    mergeは、共通祖先から`candidate`が変え、かつ`released`の内容と異なるファイルだけを`released`から変える。
    共通祖先が複数ある（同じ親から別の解消をしたmergeなど）場合は、どれか1つで残れば未反映とする。  pyfltr: allow-comment
    """
    differing = _paths(repo, released, candidate)
    if differing is None:
        return None
    if not differing:
        return False
    bases = command.optional_output(["merge-base", "--all", released, candidate], repo, timeout=_TIMEOUT_SECONDS)
    if not bases:
        return None
    for base in bases.split():
        changed = _paths(repo, base, candidate)
        if changed is None:
            return None
        if changed & differing:
            return True
    return False
