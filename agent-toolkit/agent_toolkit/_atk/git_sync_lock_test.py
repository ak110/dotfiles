import pathlib
import subprocess
import typing
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository


@pytest.mark.parametrize("previous_use", ["timeout", "released", "timeout-in-other-thread"])
def test_force_release_does_not_clear_another_lock(tmp_path: pathlib.Path, previous_use: str) -> None:
    other = _atk_git_sync.repo_lock(tmp_path, timeout=0)
    if previous_use == "released":
        with other:
            _atk_git_sync.assert_repo_lock_held(tmp_path)
        with pytest.raises(RuntimeError):
            _atk_git_sync.assert_repo_lock_held(tmp_path)

    lock = _atk_git_sync.repo_lock(tmp_path)
    with lock:
        if previous_use == "timeout":
            with pytest.raises(_atk_git_sync.RepoLockTimeoutError):
                other.acquire()
        if previous_use == "timeout-in-other-thread":
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(other.acquire)
                with pytest.raises(_atk_git_sync.RepoLockTimeoutError):
                    pending.result()
        with lock:
            other.release(force=True)
            _atk_git_sync.assert_repo_lock_held(tmp_path)
        _atk_git_sync.assert_repo_lock_held(tmp_path)

        lock.acquire()
        lock.release(force=True)
        assert not lock.is_locked
        with pytest.raises(RuntimeError):
            _atk_git_sync.assert_repo_lock_held(tmp_path)


def test_git_timeout_does_not_switch_to_another_lock(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初版")
    worktree = tmp_path / "worktree"
    git_repository.run_git(notes, "worktree", "add", "--quiet", "--detach", str(worktree))
    assert _atk_git_sync.repo_lock_path(worktree) == _atk_git_sync.repo_lock_path(notes)

    def stalled(command: list[str], **_kwargs: typing.Any) -> typing.NoReturn:
        raise process_tree.CommandTimeoutError(command, 30)

    monkeypatch.setattr(git_command, "_launch", stalled)
    for tree in (notes, worktree):
        with pytest.raises(subprocess.TimeoutExpired):
            _atk_git_sync.repo_lock(tree, timeout=0)
    plain = tmp_path / "plain"
    plain.mkdir()
    with _atk_git_sync.repo_lock(plain, timeout=0):
        _atk_git_sync.assert_repo_lock_held(plain)
