import datetime
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import git_cleanup, resources, sweep
from agent_toolkit._common import process_identity, session_activity
from agent_toolkit._testing import managed_temp_support
from agent_toolkit._testing.git_repository import git_output, init_repository, run_git

pytestmark = pytest.mark.windows

_NOW = datetime.datetime.now(datetime.UTC)


def _age(area: pathlib.Path) -> None:
    stamp = (_NOW - datetime.timedelta(days=3)).timestamp()
    for item in [*area.rglob("*"), area]:
        os.utime(item, (stamp, stamp))


@pytest.fixture(autouse=True)
def _enable_pressure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sweep.MIN_FREE_RATIO_ENV, "0.10")


@pytest.mark.parametrize("force", [False, True], ids=["space-pressure", "daily"])
@pytest.mark.parametrize("owner_source", ["marker", "activity"])
def test_sweep_unregisters_finished_worktrees_and_reclaims_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, force: bool, owner_source: str
) -> None:
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=20))
    assert not managed_temp.sweep_managed_temp(now=_NOW, force=True, retry_trials=lambda _: []).failed
    repo = init_repository(tmp_path / "repo", initial_branch="main", commit_message="base")
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        dead = managed_temp_support.ended_owner_token(monkeypatch)
        if owner_source == "activity":
            identity = process_identity.ProcessIdentity.of(owner.pid)
            assert identity is not None
            session_activity.record_activity(
                {"hook_event_name": "SessionStart", "session_id": "finished"},
                process=session_activity.HostProcess("claude", identity),
            )
        owner.communicate()
    area = managed_temp.resolve_session_temp("finished")
    if owner_source == "marker":
        (area / sweep.OWNER_FILE).write_text(dead, encoding="ascii")
    (area / "work-contract.md").write_text("retain", encoding="utf-8")
    verification = area / "pytest-verification-test"
    verification.mkdir()
    (verification / sweep.OWNER_FILE).write_text(dead, encoding="ascii")
    unmarked = area / "pytest-verification-unowned"
    unmarked.mkdir()
    (unmarked / "evidence").write_text("retain", encoding="utf-8")
    trial = area / "trial"
    run_git(repo, "worktree", "add", "-b", "trial", str(trial))
    run_git(trial, "commit", "--allow-empty", "-m", "unmerged")
    unmerged = git_output(trial, "rev-parse", "HEAD")
    detached = area / "detached"
    run_git(repo, "worktree", "add", "--detach", str(detached), "main")
    _age(area)
    monkeypatch.setattr(resources, "process_references", lambda: [])
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=8 if not force else 20))

    result = managed_temp.sweep_managed_temp(now=_NOW, force=force)

    assert not result.failed
    siblings = {area / "work-contract.md", unmarked} if force else set()
    assert set(result.deleted) == {trial, detached, verification, *siblings}
    assert git_output(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert git_output(repo, "rev-parse", "refs/heads/trial") == unmerged
    if not force:
        assert (area / "work-contract.md").read_text(encoding="utf-8") == "retain"
        assert (unmarked / "evidence").read_text(encoding="utf-8") == "retain"
    assert not managed_temp.sweep_managed_temp(now=_NOW, force=force).deleted


@pytest.mark.parametrize("force", [False, True], ids=["space-pressure", "daily"])
def test_sweep_preserves_tracked_edits(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, force: bool) -> None:
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=20))
    assert not managed_temp.sweep_managed_temp(now=_NOW, force=True, retry_trials=lambda _: []).failed
    repo = init_repository(tmp_path / "repo", files={"file": "base"}, commit_message="base")
    area = managed_temp.resolve_session_temp("tracked")
    (area / sweep.OWNER_FILE).write_text(managed_temp_support.ended_owner_token(monkeypatch), encoding="ascii")
    edits = {"assume-unchanged": "h", "skip-worktree": "S", "ordinary": "H"}
    for name in [*edits, "clean"]:
        tree = area / name
        run_git(repo, "worktree", "add", "--detach", str(tree))
        if name in {"assume-unchanged", "skip-worktree"}:
            run_git(tree, "update-index", f"--{name}", "file")
        if name in edits:
            (tree / "file").write_text("edited", encoding="utf-8")
    moved = area / "moved"
    run_git(repo, "worktree", "add", "--detach", str(moved))
    (moved / "file").write_text("unique", encoding="utf-8")
    run_git(moved, "commit", "-am", "unique")
    unique = git_output(moved, "rev-parse", "HEAD")
    run_git(moved, "switch", "--detach", "HEAD^")
    old = area / "old"
    run_git(repo, "worktree", "add", "--detach", str(old))
    (old / "file").write_text("only-old", encoding="utf-8")
    run_git(old, "commit", "-am", "only-old")
    previous = git_output(old, "rev-parse", "HEAD")
    run_git(old, "switch", "--detach", "HEAD^")
    run_git(old, "reflog", "delete", "HEAD@{1}")
    _age(area)
    monkeypatch.setattr(resources, "process_references", lambda: [])
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=20 if force else 8))

    result = managed_temp.sweep_managed_temp(now=_NOW, force=force)

    assert not result.failed
    assert set(result.deleted) == {area / "clean"}
    assert not (area / "clean").exists()
    assert git_output(repo, "worktree", "list", "--porcelain").count("worktree ") == 6
    assert previous in git_output(repo, "rev-list", "--reflog", "--all").splitlines()
    assert git_output(repo, "show", f"{previous}:file") == "only-old"
    assert unique in git_output(repo, "rev-list", "--reflog", "--all").splitlines()
    assert git_output(moved, "show", "HEAD@{1}:file") == "unique"
    for name, tag in edits.items():
        assert (area / name / "file").read_text(encoding="utf-8") == "edited"
        assert git_output(area / name, "ls-files", "-v", "file") == f"{tag} file"


@pytest.mark.parametrize(
    "keep", ["live-owner", "unknown-owner", "pending", "live-reference", "locked", "dirty", "ignored", "unique-detached"]
)
def test_sweep_keeps_unsafe_worktree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, keep: str) -> None:
    repo = init_repository(tmp_path / "repo", initial_branch="main", files={".gitignore": "ignored\n"}, commit_message="base")
    dead = managed_temp_support.ended_owner_token(monkeypatch)
    area = managed_temp.resolve_session_temp("keep")
    marker = area / sweep.OWNER_FILE
    if keep != "unknown-owner":
        marker.write_text(sweep.owner_token() if keep == "live-owner" else dead, encoding="ascii")
    trial = area / "trial"
    run_git(repo, "worktree", "add", "--detach", str(trial))
    if keep == "locked":
        run_git(repo, "worktree", "lock", str(trial))
    elif keep in {"dirty", "ignored"}:
        (trial / keep).write_text("keep", encoding="utf-8")
    elif keep == "unique-detached":
        run_git(trial, "commit", "--allow-empty", "-m", "unique")
    elif keep == "pending":
        monkeypatch.setattr(sweep.registry_index, "pending_conversations", lambda *_: {"keep"})
    monkeypatch.setattr(resources, "process_references", lambda: [trial] if keep == "live-reference" else [])
    _age(area)

    result = managed_temp.sweep_managed_temp(now=_NOW, force=True)

    assert not result.deleted and not result.failed
    assert trial.is_dir()
    assert git_output(repo, "worktree", "list", "--porcelain").count("worktree ") == 2


@pytest.mark.parametrize("backend", ["files", "reftable"])
def test_cleanup_excludes_a_commit_after_the_history_check(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", backend)
    repo = init_repository(tmp_path / "repo", commit_message="base")
    tree = tmp_path / "detached"
    run_git(repo, "worktree", "add", "--detach", str(tree))
    admin = pathlib.Path(git_output(tree, "rev-parse", "--absolute-git-dir"))

    def interrupt() -> bool:
        if not run_git(tree, "commit", "--allow-empty", "-m", "unique", check=False).returncode:
            run_git(tree, "switch", "--detach", "HEAD^")
            pytest.fail("回収中に固有コミットを作成できた")
        return True

    assert git_cleanup.remove(tree, admin, interrupt)
    assert not tree.exists()
