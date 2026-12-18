import os
import pathlib
import re
from functools import partial

from agent_toolkit._atk.wi import filters, observation_record
from agent_toolkit._atk.wi.constants import OBSERVATION_ONLY_RESUME_LINE, WI_STATE_PROCESSING, WI_TYPE_AWI
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._git import command as git_command
from agent_toolkit._git import refs as git_refs

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def observation_only(text: str) -> bool:
    """最新の観測再開記録の再開区分が反映後の観測だけを残すかを返す。実装commitの行の数は問わない。  pyfltr: allow-comment"""
    lines = observation_record.latest_lines(text) or []
    return next((line.rstrip() for line in lines if line.strip()), "") == OBSERVATION_ONLY_RESUME_LINE


def observed_commit(text: str) -> str | None:
    """最新の観測再開記録が反映後の観測だけを残すとき、その実装commitを返す。  pyfltr: allow-comment"""
    lines = observation_record.latest_lines(text) or []
    prefix = "- 実装commit: "
    oids = [line.removeprefix(prefix).strip() for line in lines if line.startswith(prefix)]
    return oids[0] if observation_only(text) and len(oids) == 1 else None


def _capture(tree: pathlib.Path, args: list[str], *, prefix: tuple[str, ...] = ()) -> str | None:
    result = git_command.run(
        ["--no-replace-objects", "-c", "advice.graftFileDeprecated=false", *prefix, *args],
        tree,
        env={**os.environ, "GIT_GRAFT_FILE": os.devnull},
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
    if options is None:
        return False
    if base_branch is None:
        target = git_refs.resolve_branch(tree, git_fn=partial(_capture, prefix=options), upstream=True)
        if target is None or target.remote is None:
            return False
        head, remote = target.ref, target.remote
    else:
        remote = _base_remote(tree, base_branch)
        if remote is None:
            return False
        head = f"refs/heads/{base_branch}" if local or remote == "." else f"refs/remotes/{remote}/{base_branch}"
    return _integrated(tree, commit, branch, head, remote, options, deleted_only=True)
