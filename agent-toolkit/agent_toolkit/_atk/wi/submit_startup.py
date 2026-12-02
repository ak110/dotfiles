from __future__ import annotations

import pathlib

from agent_toolkit._atk import run_skill_state
from agent_toolkit._common import private_directory
from agent_toolkit._git import command as git_command

_GIT_REQUIRED = "[stderr] Not inside a trusted directory and --skip-git-repo-check was not specified."


def rejected_before_conversation(record: run_skill_state.RunRecord) -> bool:
    if (
        record.engine != "codex"
        or record.status != "interrupted"
        or record.executor is not None
        or record.session_id is not None
    ):
        return False
    try:
        lines = record.log_path.read_text(encoding="utf-8").splitlines()
    except OSError, UnicodeError:
        return False
    return (
        f"実行識別子: {record.input.run_id}" in lines
        and _GIT_REQUIRED in lines
        and lines[-1] == "終了状態: exit code 1"
        and not any(line.startswith("[stdout]") for line in lines)
    )


def checkout(run_path: pathlib.Path) -> pathlib.Path:
    """受付以外のGit作業ツリーを起動に使わない。  pyfltr: allow-comment"""
    directory = run_path.parent / "checkout"
    directory.mkdir(mode=private_directory.MODE, exist_ok=True)
    metadata = directory / ".git"
    if directory.is_symlink() or metadata.is_symlink():
        raise ValueError("受付の作業ツリーとGitの管理領域にシンボリックリンクは使えない")
    if not metadata.exists():
        if any(directory.iterdir()):
            raise ValueError("受付の作業先には空のディレクトリが必要")
        git_command.run(["init", "--quiet", "--template="], directory, check=True, capture_output=True)
    root = git_command.run(
        ["rev-parse", "--show-toplevel"], directory, check=True, capture_output=True, text=True
    ).stdout.strip()
    if not metadata.is_dir() or pathlib.Path(root).resolve() != directory.resolve():
        raise ValueError("受付の作業先が専用のGit作業ツリーではない")
    return directory
