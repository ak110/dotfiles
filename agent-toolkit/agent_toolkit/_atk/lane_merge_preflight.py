from __future__ import annotations

import pathlib
import re
from typing import NamedTuple

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi import branches, frontmatter, user_comment
from agent_toolkit._git import command as git_command

_SHARED_BRANCHES = frozenset({"main", "master", "develop"})
_PREVENTION_LINE = re.compile(r"^[ \t*+`-]*再発防止[*`]*[:：][ \t*`]*(?:\n[ \t]+[-*+` \t]*)?[^\s*`]", re.MULTILINE)


def shared_branches(worktree: pathlib.Path, base_branch: str, repository: object) -> set[str]:
    settings = branches.registry().get(str(repository))
    registered = {settings.default_branch, *settings.branches} if settings else set()
    remote = lane_records.git(worktree, "for-each-ref", "--format=%(symref:lstrip=3)", "refs/remotes/origin/HEAD")
    return {base_branch, remote, *_SHARED_BRANCHES, *registered}


def conflicting_files(tree: pathlib.Path, base: str, head: str) -> list[str]:
    merged = git_command.run(
        ["-c", "core.quotePath=false", "merge-tree", "--write-tree", "--name-only", "--no-messages", base, head],
        tree,
        capture_output=True,
        text=True,
        check=False,
        timeout=lane_records.TIMEOUT,
    )
    if merged.returncode == 0:
        return []
    if merged.returncode != 1:
        raise ValueError(f"統合先との競合を確かめられない（git merge-treeが終了{merged.returncode}）: {merged.stderr.strip()}")
    return merged.stdout.splitlines()[1:]


class Problem(NamedTuple):
    """断る理由。どのWIのことか分かるよう、理由の文は必ずWIの名前で始める。 pyfltr: allow-comment(判断の理由)"""

    reason: str
    next_action: str


def problem(name: str, text: str, worktree: pathlib.Path, base_branch: str) -> Problem | None:
    data, body = frontmatter.parse_frontmatter(text) or ({}, "")
    branch = str(data.get("merge_branch", "")).strip()
    if branch.startswith("release/") or branch in shared_branches(worktree, base_branch, data.get("target_repo")):
        return Problem(f"{name}: merge_branchが共有ブランチ: {branch}", f"{name}の変更を、共有しないブランチに移してから渡す")
    if user_comment.has_user_comment(text):
        return Problem(
            f"{name}: ユーザーコメントがある",
            f"`atk wi show {name}`でユーザーコメントを読み、`agent-toolkit:process-user-comments/SKILL.md`で本文へ反映する",
        )
    if data.get("kind") == "bug" and data.get("source") != "revert" and not _PREVENTION_LINE.search(body):
        return Problem(
            f"{name}: 不具合の記録の行がないか、中身が空: 再発防止",
            "`再発防止: <再び起きる条件 → 防ぐ方法>`の行を書いた原稿を作り、"
            f"`atk wi edit {name} --append --body-file <原稿>`で足す",
        )
    return None
