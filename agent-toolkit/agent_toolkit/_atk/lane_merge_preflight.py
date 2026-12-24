from __future__ import annotations

import pathlib
import re

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi import branches, frontmatter, user_comment

_SHARED_BRANCHES = frozenset({"main", "master", "develop"})
_PREVENTION_LINE = re.compile(r"^[ \t*+`-]*再発防止[*`]*[:：][ \t*`]*(?:\n[ \t]+[-*+` \t]*)?[^\s*`]", re.MULTILINE)


def shared_branches(worktree: pathlib.Path, base_branch: str, repository: object) -> set[str]:
    settings = branches.registry().get(str(repository))
    registered = {settings.default_branch, *settings.branches} if settings else set()
    remote = lane_records.git(worktree, "for-each-ref", "--format=%(symref:lstrip=3)", "refs/remotes/origin/HEAD")
    return {base_branch, remote, *_SHARED_BRANCHES, *registered}


def preflight(text: str, worktree: pathlib.Path, base_branch: str) -> tuple[str, str]:
    data, body = frontmatter.parse_frontmatter(text) or ({}, "")
    branch = str(data.get("merge_branch", "")).strip()
    if branch.startswith("release/") or branch in shared_branches(worktree, base_branch, data.get("target_repo")):
        raise ValueError(f"merge_branchが共有ブランチ: {branch}")
    if user_comment.has_user_comment(text):
        raise ValueError("ユーザーコメントがある")
    if data.get("kind") == "bug" and data.get("source") != "revert" and not _PREVENTION_LINE.search(body):
        raise ValueError("不具合の記録の行がないか、中身が空: 再発防止")
    return branch, body
