import os
import pathlib
import subprocess
from collections.abc import Callable

from agent_toolkit._git import command as git_command
from agent_toolkit._git import stale_lock, worktrees

_IN_PROGRESS = ("rebase-apply", "rebase-merge", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START")


def registered_gitdir(git_file: pathlib.Path, area: pathlib.Path) -> pathlib.Path | None:
    try:
        content = git_file.read_text(encoding="utf-8").strip()
        if not content.startswith("gitdir: "):
            return None
        gitdir = (git_file.parent / content.removeprefix("gitdir: ")).resolve()
        if gitdir.is_relative_to(area.resolve()) or not gitdir.is_dir():
            return None
        reference = (gitdir / "gitdir").read_text(encoding="utf-8").strip()
        return gitdir if reference and os.path.samefile(gitdir / reference, git_file) else None
    except OSError, UnicodeError, ValueError:
        return None


def remove(worktree: pathlib.Path, gitdir: pathlib.Path, still_unused: Callable[[], bool]) -> bool:
    try:
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve(strict=True)
    except FileNotFoundError, UnicodeError, ValueError:
        return False
    if gitdir.parent != common / "worktrees" or any(os.path.lexists(gitdir / marker) for marker in ("locked", *_IN_PROGRESS)):
        return False

    def git(
        *args: str, check: bool = True, cwd: pathlib.Path = worktree, history: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return git_command.run(
            args,
            cwd,
            capture_output=True,
            text=True,
            check=check,
            input=history,
            timeout=10,
            recover_stale_lock=False,
        )

    if worktrees.first_unchecked_path(worktree, timeout=10) is not None:
        return False
    if git(
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignored=matching",
        "--ignore-submodules=none",
    ).stdout:
        return False
    reftable = git("rev-parse", "--show-ref-format").stdout.strip() == "reftable"
    lock = gitdir / ("reftable/tables.list.lock" if reftable else "HEAD.lock")
    try:
        with stale_lock.protect(common, lock):
            branch = git("symbolic-ref", "-q", "HEAD", check=False)
            if branch.returncode != 1 and (branch.returncode != 0 or not branch.stdout.startswith("refs/heads/")):
                return False
            # --walk-reflogsは旧値だけに残るOIDを省く。--reflogは共有履歴も含むので本体から辿れるものを除く。
            # pyfltr: allow-comment(外部制約)
            logs = ("rev-list", "--single-worktree", "--reflog", "--no-walk")
            local = set(git(*logs).stdout.splitlines()) - set(git(*logs, cwd=common).stdout.splitlines())
            history = "".join(f"{oid}\n" for oid in local)
            if git("rev-list", "-1", "--stdin", "HEAD", "--not", "--branches", history=history).stdout:
                return False
            if not still_unused():
                return False
            git(f"--git-dir={common}", "worktree", "remove", "--", str(worktree), cwd=common)
            return True
    except FileExistsError:
        return False
