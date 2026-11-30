import os
import pathlib
import subprocess
from collections.abc import Callable

from agent_toolkit._git import command as git_command

_IN_PROGRESS = ("rebase-apply", "rebase-merge", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START")
_REPOSITORY_ENV = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_WORK_TREE",
}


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
    """作業ツリーだけを外す。専用branchである証拠がないためrefは変更しない。 pyfltr: allow-comment"""

    try:
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve(strict=True)
    except FileNotFoundError, UnicodeError, ValueError:
        return False
    if gitdir.parent != common / "worktrees" or any(os.path.lexists(gitdir / marker) for marker in ("locked", *_IN_PROGRESS)):
        return False

    def git(*args: str, check: bool = True, cwd: pathlib.Path = worktree) -> subprocess.CompletedProcess[str]:
        return git_command.run(
            args,
            cwd,
            capture_output=True,
            text=True,
            check=check,
            timeout=10,
            env={name: value for name, value in os.environ.items() if name not in _REPOSITORY_ENV},
            recover_stale_lock=False,
        )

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
    branch = git("symbolic-ref", "-q", "HEAD", check=False)
    if branch.returncode == 1:
        if not git("for-each-ref", "--count=1", "--contains=HEAD", "refs/heads").stdout:
            return False
    elif branch.returncode != 0 or not branch.stdout.startswith("refs/heads/"):
        return False
    if not still_unused():
        return False
    git(f"--git-dir={common}", "worktree", "remove", "--", str(worktree), cwd=common)
    return True
