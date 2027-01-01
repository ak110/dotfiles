import json
import pathlib
import shutil
import subprocess
import sys

import pytest

from agent_toolkit._atk import trial_git, trial_worktree
from agent_toolkit._atk.managed_temp import paths, trial_registry
from agent_toolkit._common import process_identity
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.trial_worktree_support import assert_removed, one_retry, retry, target, wait_gone
from agent_toolkit._testing.trial_worktree_support import repo_fixture as repo_fixture
from agent_toolkit._testing.trial_worktree_support import scan_processes_fixture as scan_processes_fixture
from agent_toolkit._testing.trial_worktree_support import template_fixture as template_fixture

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("leaf_git_commands")]

_DAY = 86400


class _Clock:
    def __init__(self) -> None:
        self.now = 1800000000

    def time(self) -> int:
        return self.now


@pytest.fixture(name="clock")
def _clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(trial_worktree.time, "time", clock.time)
    return clock


def _abandoned(repo: pathlib.Path, *, branch: bool, hold: bool) -> tuple[trial_registry.Trial, str]:
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity
        trial = trial_worktree.create(repo, target(), branch=branch, hold=hold, owner=identity)
        (trial.path / "tracked.txt").write_text("試行の成果", encoding="utf-8")
        head = git_repository.commit_all(trial.path, "試行の成果")
        owner.communicate()
    wait_gone(identity)
    return trial, head


def _registered() -> bool:
    return bool(trial_registry.files(paths.state_root()))


def _archived(repo: pathlib.Path, trial: trial_registry.Trial) -> str:
    return git_repository.git_output(repo, "for-each-ref", "--format=%(objectname)", f"refs/atk-trial-archive/{trial.id}")


@pytest.mark.parametrize("pruned", [True, False], ids=["pruned", "registered"])
@pytest.mark.parametrize("branch", [True, False], ids=["branch", "detached"])
@pytest.mark.parametrize("hold", [True, False], ids=["hold", "plain"])
def test_sweep_clears_trial_without_directory_after_seven_days(
    repo: pathlib.Path, clock: _Clock, hold: bool, branch: bool, pruned: bool
) -> None:
    trial, head = _abandoned(repo, branch=branch, hold=hold)
    shutil.rmtree(trial.path)
    if pruned:
        git_repository.run_git(repo, "worktree", "prune", "--expire=now")
    kept_until_expiry = hold or branch or not pruned
    assert one_retry().removed == (not kept_until_expiry)
    if not kept_until_expiry:
        return
    clock.now += 7 * _DAY - 1
    assert not one_retry().removed
    clock.now += 1
    result = one_retry()
    assert result.removed, result.reason
    assert_removed(repo, trial)
    assert not _registered()
    if pruned and not branch:
        assert not _archived(repo, trial)
        return
    git_repository.run_git(repo, "gc", "--prune=now")
    clock.now += 30 * _DAY - 1
    assert not retry()
    assert _archived(repo, trial) == head
    clock.now += 1
    assert not retry()
    assert not _archived(repo, trial)


@pytest.mark.parametrize("hold", [True, False], ids=["hold", "plain"])
def test_sweep_clears_trial_when_source_repository_is_gone(repo: pathlib.Path, hold: bool) -> None:
    trial, _head = _abandoned(repo, branch=True, hold=hold)
    repo.rename(repo.with_name("gone"))
    assert not one_retry().removed, "ディレクトリが残る間は、元のリポジトリが無くても残す"
    shutil.rmtree(trial.path)
    assert one_retry().removed
    assert not _registered()


def test_archive_record_is_dropped_when_source_repository_is_gone(repo: pathlib.Path, clock: _Clock) -> None:
    trial, head = _abandoned(repo, branch=True, hold=False)
    git_repository.run_git(repo, "worktree", "remove", str(trial.path))
    assert trial_worktree.finish(trial.id, discard=True).removed
    assert _archived(repo, trial) == head
    manifests = paths.state_root() / ".sweep" / "trial-archives"
    repo.rename(repo.with_name("gone"))
    clock.now += 30 * _DAY - 1
    assert not retry() and len(list(manifests.iterdir())) == 1
    clock.now += 1
    assert not retry() and not list(manifests.iterdir())


def test_explicit_discard_archives_the_remaining_branch_at_once(repo: pathlib.Path) -> None:
    trial, head = _abandoned(repo, branch=True, hold=False)
    git_repository.run_git(repo, "worktree", "remove", str(trial.path))
    assert not trial_worktree.finish(trial.id).removed
    assert trial.ref and git_repository.git_output(repo, "rev-parse", trial.ref) == head
    result = trial_worktree.finish(trial.id, discard=True)
    assert result.removed and result.archive is not None
    assert_removed(repo, trial)
    assert git_repository.git_output(repo, "rev-parse", result.archive["ref"]) == head


def test_retry_after_interrupted_branch_deletion_keeps_the_archive(
    repo: pathlib.Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, head = _abandoned(repo, branch=True, hold=False)
    git_repository.run_git(repo, "worktree", "remove", str(trial.path))
    assert not one_retry().removed
    clock.now += 7 * _DAY

    def interrupted(*_args: object) -> None:
        raise OSError("中断")

    with monkeypatch.context() as patch:
        patch.setattr(trial_git, "delete_ref", interrupted)
        assert not one_retry().removed
    assert trial.ref and git_repository.git_output(repo, "rev-parse", trial.ref) == head
    assert one_retry().removed
    assert_removed(repo, trial)
    assert _archived(repo, trial) == head


def test_trial_archived_while_locked_is_cleared_after_its_directory_disappears(repo: pathlib.Path, clock: _Clock) -> None:
    trial, head = _abandoned(repo, branch=True, hold=False)
    (trial.path / "tracked.txt").write_text("未コミットの差分", encoding="utf-8")
    git_repository.run_git(repo, "worktree", "lock", str(trial.path))
    assert not one_retry().removed
    clock.now += 7 * _DAY
    assert not one_retry().removed
    archived = _archived(repo, trial)
    assert archived and archived != head
    git_repository.run_git(repo, "worktree", "unlock", str(trial.path))
    shutil.rmtree(trial.path)
    result = one_retry()
    assert result.removed, result.reason
    assert_removed(repo, trial)
    assert _archived(repo, trial) == archived
    assert git_repository.git_output(repo, "show", f"{archived}:tracked.txt") == "未コミットの差分"


def test_missing_trial_of_a_living_owner_is_kept(repo: pathlib.Path, clock: _Clock) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)
    git_repository.run_git(repo, "worktree", "remove", str(trial.path))
    file = trial_registry.record_file(paths.state_root(), trial.id)
    value = json.loads(file.read_text(encoding="utf-8"))
    file.write_text(json.dumps({**value, "inactive_since": clock.now - 8 * _DAY}), encoding="utf-8")
    result = one_retry()
    assert not result.removed and "所有プロセスが生存" in result.reason
    assert trial.ref and git_repository.git_output(repo, "for-each-ref", trial.ref)
