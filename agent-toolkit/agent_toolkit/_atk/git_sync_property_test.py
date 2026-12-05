"""Git同期の履歴と未commit内容の保持を、実Gitの生成操作と分岐の再現で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import ast
import pathlib
import subprocess
import tempfile

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from agent_toolkit._atk import git_sync
from agent_toolkit._testing import git_repository


def _direct_git_init_lines(source: str) -> list[int]:
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args or not isinstance(node.args[0], (ast.List, ast.Tuple)):
            continue
        argv = node.args[0].elts
        if (
            len(argv) >= 2
            and isinstance(argv[0], ast.Constant)
            and argv[0].value == "git"
            and any(isinstance(word, ast.Constant) and word.value == "init" for word in argv[1:])
        ):
            lines.append(node.lineno)
    return lines


def test_git_initialization_is_owned_by_shared_test_helper() -> None:
    assert _direct_git_init_lines('subprocess.run(["git", "init", "repo"])') == [1]
    assert _direct_git_init_lines('runner(["git", "-C", "repo", "init", "--bare"])') == [1]
    assert not _direct_git_init_lines("git_repository.init_repository(path)")
    root = pathlib.Path(__file__).resolve().parents[2]
    violations = [
        f"{path.relative_to(root)}:{line}"
        for path in root.rglob("*_test.py")
        if '"init"' in (source := path.read_text(encoding="utf-8")) or "'init'" in source
        for line in _direct_git_init_lines(source)
    ]
    assert not violations, "初期化は_testing/git_repository.pyへ集約する: " + ", ".join(violations)


def _init_synced_repositories(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(root / "origin.git")
    local = git_repository.init_repository(root / "local", initial_branch="main", origin=str(remote))
    (local / "base.txt").write_text("base\n", encoding="utf-8")
    git_repository.commit_all(local, "base")
    git_repository.run_git(local, "push", "-u", "origin", "main")
    actor = root / "actor"
    git_repository.run_git(root, "clone", "--branch", "main", str(remote), str(actor))
    git_repository.run_git(actor, "config", "user.name", "Test")
    git_repository.run_git(actor, "config", "user.email", "test@example.invalid")
    return remote, local, actor


@settings(max_examples=2, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(choices=st.lists(st.integers(min_value=0, max_value=100), min_size=8, max_size=18))
@pytest.mark.cpu_limit(3.5, reason="固定8操作で主要分岐を通し、実Gitの生成例を5から2へ削減する。削減前の所有CPU最大4.515秒。")
def test_generated_operations_preserve_history_and_uncommitted_content(tmp_path: pathlib.Path, choices: list[int]) -> None:
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        remote, local, actor = _init_synced_repositories(pathlib.Path(directory))
        local_changes: set[str] = {"base.txt"}
        remote_changes = set(local_changes)
        dirty = False
        # 固定の操作列で分岐・保留・再試行を通し、以後の順序は生成値から選ぶ。
        prefix = ["local", "remote", "edit", "push", "pull", "clean", "pull", "push"]
        operations: list[str | int] = [*prefix, *choices]
        with git_sync.repo_lock(local):
            for step, choice in enumerate(operations):
                valid = ["local", "remote", "pull", "push", "clean" if dirty else "edit"]
                operation = choice if isinstance(choice, str) else valid[choice % len(valid)]
                if operation in {"local", "remote"}:
                    target = local if operation == "local" else actor
                    if operation == "remote":
                        git_repository.run_git(actor, "fetch", "origin")
                        git_repository.run_git(actor, "reset", "--hard", "origin/main")
                    name = f"{operation}-{step}.txt"
                    (target / name).write_text(name, encoding="utf-8")
                    git_repository.run_git(target, "add", "--", name)
                    git_repository.run_git(target, "commit", "-m", name)
                    if operation == "local":
                        local_changes.add(name)
                    else:
                        git_repository.run_git(actor, "push", "origin", "main")
                        remote_changes.add(name)
                elif operation in {"edit", "clean"}:
                    dirty = operation == "edit"
                    (local / "base.txt").write_text("uncommitted\n" if dirty else "base\n", encoding="utf-8")
                else:
                    diverged = bool(local_changes - remote_changes) and bool(remote_changes - local_changes)
                    blocked = dirty and diverged
                    if operation == "pull":
                        if blocked:
                            with pytest.raises(subprocess.CalledProcessError):
                                git_sync.pull(local)
                        else:
                            git_sync.pull(local)
                            local_changes |= remote_changes
                    else:
                        git_sync.push_pending_commits(local)
                        if not blocked:
                            local_changes |= remote_changes
                            remote_changes = set(local_changes)
                        assert git_sync.push_was_deferred(local) is blocked
                observed = set(git_repository.git_output(local, "ls-tree", "--name-only", "HEAD").splitlines())
                assert observed == local_changes
                assert (local / "base.txt").read_text(encoding="utf-8") == ("uncommitted\n" if dirty else "base\n")

                if operation in {"remote", "push"}:
                    published = set(git_repository.git_output(remote, "ls-tree", "--name-only", "main").splitlines())
                    assert published == remote_changes

            subjects = set(git_repository.git_output(local, "log", "--format=%s").splitlines())
            assert local_changes - {"base.txt"} <= subjects
            if dirty:
                (local / "base.txt").write_text("base\n", encoding="utf-8")
            git_sync.pull(local)
            git_sync.push_pending_commits(local)


def test_sync_operations_keep_rebase_in_progress_unchanged(tmp_path: pathlib.Path) -> None:
    """競合で止まったrebase中間状態では、pullとpushがRebaseInProgressErrorを送出してHEADと作業ツリーを変えない。"""
    _, local, actor = _init_synced_repositories(tmp_path)
    with git_sync.repo_lock(local):
        for target, value in ((actor, "remote conflict\n"), (local, "local conflict\n")):
            (target / "base.txt").write_text(value, encoding="utf-8")
            git_repository.commit_all(target, value.strip())
        git_repository.run_git(actor, "push", "origin", "main")
        with pytest.raises(subprocess.CalledProcessError):
            git_sync.pull(local)
        assert git_sync.is_rebase_in_progress(local)
        before = (git_repository.git_output(local, "rev-parse", "HEAD"), (local / "base.txt").read_bytes())
        for operation in (git_sync.pull, git_sync.push_pending_commits):
            with pytest.raises(git_sync.RebaseInProgressError):
                operation(local)
            assert before == (git_repository.git_output(local, "rev-parse", "HEAD"), (local / "base.txt").read_bytes())
        git_repository.run_git(local, "rebase", "--abort")
        assert not git_sync.is_rebase_in_progress(local)


@pytest.mark.parametrize("dirty", [False, True])
def test_redundant_divergence_is_aligned_to_upstream_only_in_a_clean_worktree(tmp_path: pathlib.Path, dirty: bool) -> None:
    _, local, actor = _init_synced_repositories(tmp_path)
    (actor / "remote.txt").write_text("remote\n", encoding="utf-8")
    git_repository.commit_all(actor, "remote")
    git_repository.run_git(actor, "push", "origin", "main")
    (local / "local.txt").write_text("local\n", encoding="utf-8")
    git_repository.commit_all(local, "local")
    git_repository.run_git(local, "fetch", "origin")
    upstream = git_repository.git_output(local, "rev-parse", "@{u}")
    before = git_repository.git_output(local, "rev-parse", "HEAD")
    if dirty:
        (local / "base.txt").write_text("uncommitted\n", encoding="utf-8")

    with git_sync.repo_lock(local):
        if dirty:
            with pytest.raises(subprocess.CalledProcessError):
                git_sync.pull(local, redundant_divergence=lambda _path: True)
        else:
            git_sync.pull(local, redundant_divergence=lambda _path: True)

    assert git_repository.git_output(local, "rev-parse", "HEAD") == (before if dirty else upstream)
    if dirty:
        assert (local / "base.txt").read_text(encoding="utf-8") == "uncommitted\n"
