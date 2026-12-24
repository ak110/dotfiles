import os
import pathlib
import re
import time
from functools import partial

from agent_toolkit._atk.wi import filters, observation_record, partial_record
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING, WI_TYPE_AWI
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._git import command as git_command
from agent_toolkit._git import refs as git_refs

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def observation_only(text: str) -> bool:
    """再開記録の値が反映後の観測だけを残すかを返す。実装commitの有無は問わない。  pyfltr: allow-comment"""
    value = observation_record.read(text)
    return value is not None and value.observing


def observed_commit(text: str) -> str | None:
    """再開記録の値が反映後の観測だけを残すとき、その実装commitを返す。  pyfltr: allow-comment"""
    value = observation_record.read(text)
    return value.commit if value is not None and value.observing else None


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


def integrated(
    tree: pathlib.Path,
    commit: str,
    branch: str,
    base_branch: str,
    head: str,
) -> bool:
    options = _local_options(tree)
    remote = _base_remote(tree, base_branch)
    return options is not None and remote is not None and _integrated(tree, commit, branch, head, remote, options)


def _integrated(
    tree: pathlib.Path,
    commit: str,
    branch: str,
    head: str,
    remote: str,
    options: tuple[str, ...],
    *,
    deleted_only: bool = False,
) -> bool:
    capture = partial(_capture, tree, prefix=options)
    if not _OID.fullmatch(commit) or capture(["check-ref-format", f"refs/heads/{branch}"]) is None:
        return False
    refs = {f"refs/heads/{branch}"}
    if remote != ".":
        refs.add(f"refs/remotes/{remote}/{branch}")
    listing = capture(["for-each-ref", "--format=%(refname) %(objectname)", *sorted(refs)])
    if listing is None:
        return False
    heads = [oid for line in listing.splitlines() for ref, _, oid in [line.partition(" ")] if ref in refs]
    if deleted_only and heads:
        return False
    if capture(["cat-file", "-t", commit]) != "commit":
        return False
    if capture(["merge-base", "--is-ancestor", commit, head]) is None:
        return False
    return all(
        capture(["merge-base", "--is-ancestor", commit, oid]) is not None
        and capture(["merge-base", "--is-ancestor", oid, head]) is not None
        for oid in heads
    )


def obsolete(
    tree: pathlib.Path, text: str, state: str, kind: str | None, *, base_branch: str | None, local: bool = False
) -> bool:
    if state != WI_STATE_PROCESSING or kind != WI_TYPE_AWI:
        return False
    branch = filters.merge_branch(kind, (parse_frontmatter(text) or ({}, ""))[0])
    if branch is None or (commit := observed_commit(text)) is None or not _OID.fullmatch(commit):
        return False
    options = _local_options(tree)
    if options is None or (base := _base_head(tree, base_branch, options, local=local)) is None:
        return False
    head, remote = base
    return _integrated(tree, commit, branch, head, remote, options, deleted_only=True)


def _base_head(
    tree: pathlib.Path, base_branch: str | None, options: tuple[str, ...], *, local: bool = False
) -> tuple[str, str] | None:
    """統合先の先端のrefとremoteを返す。系統の指定がなければ、作業ツリーのupstreamを統合先とする。  pyfltr: allow-comment"""
    if base_branch is None:
        target = git_refs.resolve_branch(tree, git_fn=partial(_capture, prefix=options), upstream=True)
        return None if target is None or target.remote is None else (target.ref, target.remote)
    remote = _base_remote(tree, base_branch)
    if remote is None:
        return None
    return (f"refs/heads/{base_branch}" if local or remote == "." else f"refs/remotes/{remote}/{base_branch}"), remote


_PUBLISHED: set[tuple[pathlib.Path, str | None, str]] = set()
"""公開済みと確かめたcommit。`atk serve`が一覧のたびにgitを動かさないよう、プロセスの間だけ覚える。  pyfltr: allow-comment"""


def published(tree: pathlib.Path, text: str, *, base_branch: str | None) -> bool:
    """反映後の観測だけが残るWIの実装commitが、公開された系統の取得済みrefに含まれるかを返す。

    確かめられない時は偽を返し、後続を待たせる。  pyfltr: allow-comment
    """
    commit = observed_commit(text)
    if commit is None or not _OID.fullmatch(commit) or partial_record.follows_observation(text):
        return False
    key = (tree, base_branch, commit)
    if key in _PUBLISHED:
        return True
    if not tree.is_dir() or (options := _local_options(tree)) is None:
        return False
    base = _base_head(tree, base_branch, options)
    if base is None or _capture(tree, ["merge-base", "--is-ancestor", commit, base[0]], prefix=options) is None:
        return False
    _PUBLISHED.add(key)
    return True


_RECHECK_SECONDS = 60.0
_awaiting: dict[tuple[pathlib.Path, str | None, tuple[str, ...]], tuple[float, bool]] = {}
"""公開待ちかを確かめた時刻と結果。`atk serve`が一覧のたびにgitを動かさないために持つ。  pyfltr: allow-comment"""


def base_known(tree: pathlib.Path, base_branch: str | None) -> bool:
    """公開された系統の取得済みrefが手元にあるかを返す。  pyfltr: allow-comment"""
    if not tree.is_dir() or (options := _local_options(tree)) is None:
        return False
    base = _base_head(tree, base_branch, options)
    return base is not None and _capture(tree, ["rev-parse", "--verify", "--quiet", base[0]], prefix=options) is not None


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
    base = None if options is None else _base_head(tree, base_branch, options)
    if options is not None and base is not None:
        arguments = ["rev-list", "--max-count=1", *commits, "--not", base[0], "--"]
        if _capture(tree, arguments, prefix=options) == "":
            _PUBLISHED.update((tree, base_branch, commit) for commit in commits)
            return False
    awaiting = base_known(tree, base_branch)
    _awaiting[key] = (time.monotonic(), awaiting)
    return awaiting
