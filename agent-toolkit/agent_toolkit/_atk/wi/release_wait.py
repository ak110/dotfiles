"""採用された実装が、公開された系統へ入ったかを確かめる。  pyfltr: allow-comment"""

import os
import pathlib
import time
from functools import partial

from agent_toolkit._git import command as git_command
from agent_toolkit._git import refs as git_refs


def _capture(tree: pathlib.Path, args: list[str], *, prefix: tuple[str, ...] = ()) -> str | None:
    result = git_command.run(
        ["--no-replace-objects", "-c", "advice.graftFileDeprecated=false", *prefix, *args],
        tree,
        env=git_command.repository_environment(GIT_GRAFT_FILE=os.devnull),
        capture_output=True,
        text=True,
        check=False,
        recover_stale_lock=False,
    )
    return result.stdout.strip() if result.returncode == 0 and not result.stderr.strip() else None


def _local_options(tree: pathlib.Path) -> tuple[str, ...] | None:
    config = git_command.run(
        ["config", "--name-only", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$"],
        tree,
        capture_output=True,
        text=True,
        check=False,
        recover_stale_lock=False,
    )
    if config.returncode == 1 and not config.stderr:
        return ()
    if config.returncode or config.stderr or _capture(tree, ["--no-lazy-fetch", "--version"]) is None:
        return None
    return ("--no-lazy-fetch",)


def _base_remote(tree: pathlib.Path, base_branch: str) -> str | None:
    result = git_command.run(
        ["config", "--get", f"branch.{base_branch}.remote"], tree, capture_output=True, text=True, check=False
    )
    if result.returncode not in (0, 1) or result.stderr.strip():
        return None
    return result.stdout.strip() or "origin"


def _base_ref(tree: pathlib.Path, base_branch: str | None, options: tuple[str, ...]) -> str | None:
    """統合先の先端のrefを返す。系統の指定がなければ、作業ツリーのupstreamを統合先とする。  pyfltr: allow-comment"""
    if base_branch is None:
        target = git_refs.resolve_branch(tree, git_fn=partial(_capture, prefix=options), upstream=True)
        return None if target is None or target.remote is None else target.ref
    remote = _base_remote(tree, base_branch)
    if remote is None:
        return None
    return f"refs/heads/{base_branch}" if remote == "." else f"refs/remotes/{remote}/{base_branch}"


_PUBLISHED: set[tuple[pathlib.Path, str | None, str]] = set()
"""公開済みと確かめたcommit。`atk serve`が一覧のたびにgitを動かさないよう、プロセスの間だけ覚える。  pyfltr: allow-comment"""

_RECHECK_SECONDS = 60.0
_awaiting: dict[tuple[pathlib.Path, str | None, tuple[str, ...]], tuple[float, bool]] = {}
"""公開待ちかを確かめた時刻と結果。`atk serve`が一覧のたびにgitを動かさないために持つ。  pyfltr: allow-comment"""


def base_known(tree: pathlib.Path, base_branch: str | None) -> bool:
    """公開された系統の取得済みrefが手元にあるかを返す。  pyfltr: allow-comment"""
    if not tree.is_dir() or (options := _local_options(tree)) is None:
        return False
    base = _base_ref(tree, base_branch, options)
    return base is not None and _capture(tree, ["rev-parse", "--verify", "--quiet", base], prefix=options) is not None


def awaits_release(tree: pathlib.Path, commits: tuple[str, ...], *, base_branch: str | None) -> bool:
    """commitのどれかが、公開された系統の取得済みrefにまだ含まれないかを返す。

    手元にないcommitは、ほかの場所で採用されてまだ公開されていないとみなす。
    系統のrefが手元になければ、待っても判定が変わらないため、待たせない。  pyfltr: allow-comment
    """
    if all((tree, base_branch, commit) in _PUBLISHED for commit in commits):
        return False
    key = (tree, base_branch, commits)
    checked_at, awaiting = _awaiting.get(key, (float("-inf"), False))
    if time.monotonic() - checked_at < _RECHECK_SECONDS:
        return awaiting
    options = _local_options(tree)
    base = None if options is None else _base_ref(tree, base_branch, options)
    if options is not None and base is not None:
        arguments = ["rev-list", "--max-count=1", *commits, "--not", base, "--"]
        if _capture(tree, arguments, prefix=options) == "":
            _PUBLISHED.update((tree, base_branch, commit) for commit in commits)
            return False
    awaiting = base_known(tree, base_branch)
    _awaiting[key] = (time.monotonic(), awaiting)
    return awaiting
