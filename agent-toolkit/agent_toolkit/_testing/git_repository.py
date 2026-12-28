import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command

_TIMEOUT_SECONDS = 60


@pytest.fixture
def leaf_git_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    def launch(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(command, **kwargs)  # noqa: PLW1510

    monkeypatch.setattr(git_command, "_launch", launch)


def time_out(monkeypatch: pytest.MonkeyPatch, *words: str) -> None:
    launch = git_command._launch

    def stalled(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if any(tuple(command[index : index + len(words)]) == words for index in range(len(command))):
            raise process_tree.CommandTimeoutError(command, 10)
        return launch(command, **kwargs)

    monkeypatch.setattr(git_command, "_launch", stalled)


def run_git(
    repository: pathlib.Path,
    *arguments: str,
    check: bool = True,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=None if env is None else dict(env),
        timeout=_TIMEOUT_SECONDS,
    )


def git_output(repository: pathlib.Path, *arguments: str, env: Mapping[str, str] | None = None) -> str:
    return run_git(repository, *arguments, env=env).stdout.strip()


def init_repository(
    path: pathlib.Path,
    *,
    initial_branch: str | None = None,
    origin: str | None = None,
    files: Mapping[str, str] | None = None,
    commit_message: str | None = None,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    branch_arguments = () if initial_branch is None else (f"--initial-branch={initial_branch}",)
    run_git(path, "init", "--quiet", *branch_arguments)
    if origin is not None:
        run_git(path, "remote", "add", "origin", origin)
    for relative, content in (files or {}).items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if commit_message is not None:
        commit_all(path, commit_message, env=env)
    return path


def init_bare_repository(path: pathlib.Path, *, initial_branch: str = "main") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    run_git(path.parent, "init", "--quiet", "--bare", f"--initial-branch={initial_branch}", str(path))
    return path


def commit_all(repository: pathlib.Path, message: str, *, env: Mapping[str, str] | None = None) -> str:
    run_git(repository, "add", "-A", env=env)
    # コミットの後に切り離されて動く保守は、試験がリポジトリを写す間に`.git`のロックを作って消す。
    # pyfltr: allow-comment(外部制約)
    run_git(repository, "-c", "maintenance.auto=false", "commit", "--quiet", "--allow-empty", "-m", message, env=env)
    return git_output(repository, "rev-parse", "HEAD")


def diverging_resolutions(repository: pathlib.Path) -> tuple[str, str]:
    base = git_output(repository, "rev-parse", "HEAD")
    run_git(repository, "checkout", "--quiet", "-b", "resolution-one", base)
    (repository / "resolved.txt").write_text("one\n", encoding="utf-8")
    first_parent = commit_all(repository, "feat: 一方")
    run_git(repository, "checkout", "--quiet", "-b", "resolution-two", base)
    (repository / "resolved.txt").write_text("two\n", encoding="utf-8")
    second_parent = commit_all(repository, "feat: 他方")
    merges = []
    for resolution in ("first resolution", "second resolution"):
        run_git(repository, "checkout", "--quiet", "--detach", first_parent)
        run_git(repository, "merge", "--quiet", "--no-ff", "--no-edit", second_parent, check=False)
        (repository / "resolved.txt").write_text(resolution + "\n", encoding="utf-8")
        merges.append(commit_all(repository, f"merge: {resolution}"))
    return merges[0], merges[1]
