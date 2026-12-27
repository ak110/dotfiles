from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys
import threading
import typing

import pytest

from agent_toolkit._atk import worktree_content  # noqa: E402
from agent_toolkit._atk import worktree_stash as stash  # noqa: E402
from agent_toolkit._common import file_lock as _file_lock  # noqa: E402
from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository

_SCRIPT = pathlib.Path(stash.__file__).resolve().parents[1] / "atk.py"


def _make_repository(tmp_path: pathlib.Path, name: str = "repo") -> pathlib.Path:
    repo = tmp_path / name
    git_repository.init_repository(repo, initial_branch="main")
    git_repository.run_git(repo, "config", "user.name", "test")
    git_repository.run_git(repo, "config", "user.email", "test@example.invalid")
    (repo / "state.txt").write_text("base\n", encoding="utf-8")
    git_repository.run_git(repo, "add", "state.txt")
    git_repository.run_git(repo, "commit", "-m", "base")
    return repo


def _make_worktrees(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    repo = _make_repository(tmp_path)
    first = tmp_path / "first"
    second = tmp_path / "second"
    git_repository.run_git(repo, "worktree", "add", "-b", "first", str(first), "main")
    git_repository.run_git(repo, "worktree", "add", "-b", "second", str(second), "main")
    for worktree in (first, second):
        git_repository.run_git(worktree, "config", "user.name", "test")
        git_repository.run_git(worktree, "config", "user.email", "test@example.invalid")
    return repo, first, second


def _make_changes(worktree: pathlib.Path, marker: str) -> None:
    (worktree / "state.txt").write_text(f"{marker}-staged\n", encoding="utf-8")
    git_repository.run_git(worktree, "add", "state.txt")
    (worktree / "state.txt").write_text(f"{marker}-unstaged\n", encoding="utf-8")
    (worktree / "untracked.txt").write_text(f"{marker}-untracked\n", encoding="utf-8")


def _stash_command(worktree: pathlib.Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = str(worktree / "gitconfig-global")
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "worktree-stash", *arguments],
        cwd=worktree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _save(worktree: pathlib.Path, label: str) -> subprocess.CompletedProcess[str]:
    return _stash_command(worktree, "save", "--label", label)


def _drop(worktree: pathlib.Path, identifier: str) -> subprocess.CompletedProcess[str]:
    return _stash_command(worktree, "drop", identifier)


def test_two_worktrees_can_save_concurrently_and_restore_three_states(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, first, second = _make_worktrees(tmp_path)
    _make_changes(first, "first")
    _make_changes(second, "second")
    first_recorded = threading.Event()
    release_first = threading.Event()
    second_lock_attempt = threading.Event()
    second_record = threading.Event()
    results: dict[str, int] = {}
    record, clear = worktree_content.record, worktree_content.clear
    original_acquire_lock = _file_lock.acquire_lock

    def observed_record(worktree: pathlib.Path, message: str) -> str | None:
        if worktree == second:
            second_record.set()
        return record(worktree, message)

    def synchronized_clear(worktree: pathlib.Path, oid: str) -> list[str]:
        if worktree == first:
            first_recorded.set()
            assert release_first.wait(timeout=20)
        return clear(worktree, oid)

    def observed_acquire_lock(lock_file: typing.IO) -> None:
        if threading.current_thread().name == "second-save":
            second_lock_attempt.set()
        original_acquire_lock(lock_file)

    def save(label: str, worktree: pathlib.Path) -> None:
        results[label] = stash.save(label, cwd=worktree)

    monkeypatch.setattr(worktree_content, "record", observed_record)
    monkeypatch.setattr(worktree_content, "clear", synchronized_clear)
    monkeypatch.setattr(_file_lock, "acquire_lock", observed_acquire_lock)
    first_thread = threading.Thread(target=save, args=("first-save", first), name="first-save")
    second_thread = threading.Thread(target=save, args=("second-save", second), name="second-save")
    first_thread.start()
    assert first_recorded.wait(timeout=20)
    second_thread.start()
    try:
        assert second_lock_attempt.wait(timeout=20)
        assert not second_record.is_set()
    finally:
        release_first.set()
        first_thread.join(timeout=20)
        second_thread.join(timeout=20)
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert results == {"first-save": 0, "second-save": 0}
    assert second_record.is_set()
    assert git_repository.run_git(repo, "rev-parse", "--verify", "refs/stash", check=False).returncode != 0

    _assert_restored(first, "refs/worktree/first-save", "first")
    _assert_restored(second, "refs/worktree/second-save", "second")


def test_existing_stash_is_preserved(tmp_path: pathlib.Path) -> None:
    repo, first, _second = _make_worktrees(tmp_path)
    (repo / "existing.txt").write_text("existing\n", encoding="utf-8")
    git_repository.run_git(repo, "stash", "push", "--include-untracked", "-m", "existing")
    before = git_repository.run_git(repo, "rev-parse", "--verify", "refs/stash").stdout.strip()
    _make_changes(first, "first")

    result = _save(first, "new-save")

    assert result.returncode == 0, result.stderr
    assert git_repository.run_git(repo, "rev-parse", "--verify", "refs/stash").stdout.strip() == before
    assert git_repository.run_git(first, "rev-parse", "--verify", "refs/worktree/new-save").returncode == 0


@pytest.mark.parametrize("name", ["日本語 [a].txt", " leading.txt"])
def test_save_accepts_an_intent_to_add_file(tmp_path: pathlib.Path, name: str) -> None:
    repo = _make_repository(tmp_path)
    (repo / "state.txt").write_text("changed\n", encoding="utf-8")
    (repo / name).write_text("intent\n", encoding="utf-8")
    git_repository.run_git(repo, "add", "--intent-to-add", ".")

    result = _save(repo, "intent")

    assert result.returncode == 0, result.stderr
    assert git_repository.run_git(repo, "status", "--short").stdout == ""
    git_repository.run_git(repo, "stash", "apply", "--index", "refs/worktree/intent")
    assert (repo / "state.txt").read_text(encoding="utf-8") == "changed\n"
    assert (repo / name).read_text(encoding="utf-8") == "intent\n"


@pytest.mark.parametrize("stderr", ["壊れた\n", "壊れた\n".encode()])
def test_record_failure_shows_text_and_binary_diagnostics(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stderr: str | bytes
) -> None:
    repo = _make_repository(tmp_path)

    def fail(*_args: object) -> typing.NoReturn:
        raise subprocess.CalledProcessError(1, ["git"], stderr=stderr)

    monkeypatch.setattr(worktree_content, "record", fail)
    assert stash.save("label", cwd=repo) == 1
    assert "退避を記録できない: 壊れた\n" in capsys.readouterr().err


def test_failed_save_does_not_offer_an_unrelated_stash(tmp_path: pathlib.Path) -> None:
    repo = _make_repository(tmp_path)
    (repo / "state.txt").write_text("stashed\n", encoding="utf-8")
    git_repository.run_git(repo, "stash", "push")
    unrelated = git_repository.run_git(repo, "rev-parse", "refs/stash").stdout.strip()
    (repo / "state.txt").write_text("committed\n", encoding="utf-8")
    git_repository.run_git(repo, "commit", "-am", "other")
    git_repository.run_git(repo, "stash", "apply", check=False)

    result = _save(repo, "conflicted")

    assert result.returncode == 1
    assert unrelated not in result.stderr
    assert "作業ツリーは変えていない" in result.stderr


@pytest.mark.parametrize("label", ["../bad", "", "-leading"])
def test_invalid_label_is_rejected_before_changes(tmp_path: pathlib.Path, label: str) -> None:
    _repo, first, _second = _make_worktrees(tmp_path)
    _make_changes(first, "first")
    before = git_repository.run_git(first, "status", "--short").stdout

    result = _save(first, label)

    assert result.returncode == 2
    assert git_repository.run_git(first, "status", "--short").stdout == before
    assert (
        git_repository.run_git(first, "show-ref", "--verify", "--quiet", f"refs/worktree/{label}", check=False).returncode != 0
    )


def test_duplicate_label_and_no_changes_are_rejected(tmp_path: pathlib.Path) -> None:
    _repo, first, _second = _make_worktrees(tmp_path)
    assert _save(first, "empty").returncode == 2
    _make_changes(first, "first")
    assert _save(first, "same").returncode == 0
    (first / "new.txt").write_text("keep\n", encoding="utf-8")
    before = git_repository.run_git(first, "status", "--short").stdout

    duplicate = _save(first, "same")

    assert duplicate.returncode == 2
    assert git_repository.run_git(first, "status", "--short").stdout == before
    assert git_repository.run_git(first, "show-ref", "--verify", "--quiet", "refs/worktree/same", check=False).returncode == 0


def test_save_refuses_queue_repository_worktree(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    queue_repository = _make_repository(tmp_path, "private-notes")
    target_repository = _make_repository(tmp_path, "target")
    _make_changes(queue_repository, "queue")
    _make_changes(target_repository, "target")
    queue_status = git_repository.run_git(queue_repository, "status", "--short").stdout
    args = argparse.Namespace(command="save", label="queue-save")

    monkeypatch.chdir(queue_repository)
    assert stash.dispatch(args, private_notes=queue_repository) == 2
    error = capsys.readouterr().err
    assert "private-notes" in error
    assert "次の操作: " in error
    assert "atk wi・atk wi-processing-listsのコマンドかatk serveの画面" in error
    assert "atk wi commit" in error
    assert git_repository.run_git(queue_repository, "status", "--short").stdout == queue_status
    assert (
        git_repository.run_git(
            queue_repository, "show-ref", "--verify", "--quiet", "refs/worktree/queue-save", check=False
        ).returncode
        == 1
    )
    monkeypatch.chdir(target_repository)
    args.label = "target-save"
    assert stash.dispatch(args, private_notes=queue_repository) == 0


def test_drop_refuses_queue_repository_worktree(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    queue_repository = _make_repository(tmp_path, "private-notes")
    target_repository = _make_repository(tmp_path, "target")
    ref = "refs/worktree/drop-target"
    for repository in (queue_repository, target_repository):
        oid = git_repository.run_git(repository, "rev-parse", "HEAD").stdout.strip()
        git_repository.run_git(repository, "update-ref", ref, oid)
    args = argparse.Namespace(command="drop", identifier=ref)

    monkeypatch.chdir(queue_repository)
    assert stash.dispatch(args, private_notes=queue_repository) == 2
    error = capsys.readouterr().err
    assert "private-notes" in error
    assert "次の操作: " in error
    assert "atk wi・atk wi-processing-listsのコマンドかatk serveの画面" in error
    assert "atk wi commit" in error
    assert git_repository.run_git(queue_repository, "show-ref", "--verify", "--quiet", ref).returncode == 0
    monkeypatch.chdir(target_repository)
    assert stash.dispatch(args, private_notes=queue_repository) == 0
    assert git_repository.run_git(target_repository, "show-ref", "--verify", "--quiet", ref, check=False).returncode == 1


def test_save_that_cannot_be_recorded_leaves_the_worktree(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worktree = _make_repository(tmp_path)
    _make_changes(worktree, "failure")
    before = git_repository.run_git(worktree, "status", "--porcelain=v1").stdout
    monkeypatch.setattr(stash, "_update_refs", lambda *_arguments: "injected failure")

    assert stash.save("failure", cwd=worktree) == 1

    error = capsys.readouterr().err
    assert "injected failure" in error
    assert "作業ツリーは変えていない" in error
    assert git_repository.run_git(worktree, "status", "--porcelain=v1").stdout == before
    assert git_repository.run_git(worktree, "show", ":state.txt").stdout == "failure-staged\n"
    assert (worktree / "untracked.txt").read_text(encoding="utf-8") == "failure-untracked\n"
    assert not git_repository.run_git(worktree, "for-each-ref", "refs/worktree", "refs/atk", "refs/stash").stdout


def test_fixed_lock_file_is_reused(tmp_path: pathlib.Path) -> None:
    _repo, first, _second = _make_worktrees(tmp_path)
    _make_changes(first, "first")
    common = pathlib.Path(git_repository.run_git(first, "rev-parse", "--git-common-dir").stdout.strip()).resolve()

    assert _save(first, "lock-save").returncode == 0
    lock_path = common / "agent-toolkit-stash.lock"
    assert lock_path.is_file()
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        _file_lock.acquire_lock(lock_file)
        _file_lock.release_lock(lock_file)


def test_drop_removes_only_the_selected_worktree_ref(tmp_path: pathlib.Path) -> None:
    _repo, first, second = _make_worktrees(tmp_path)
    _make_changes(first, "first")
    _make_changes(second, "second")
    assert _save(first, "first-save").returncode == 0
    assert _save(second, "second-save").returncode == 0

    result = _drop(first, "refs/worktree/first-save")

    assert result.returncode == 0, result.stderr
    assert (
        git_repository.run_git(first, "show-ref", "--verify", "--quiet", "refs/worktree/first-save", check=False).returncode
        == 1
    )
    assert git_repository.run_git(second, "show-ref", "--verify", "--quiet", "refs/worktree/second-save").returncode == 0


def test_drop_uses_the_oid_observed_under_the_lock(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = _make_repository(tmp_path)
    _make_changes(worktree, "saved")
    ref = "refs/worktree/drop-target"
    assert _save(worktree, "drop-target").returncode == 0
    original_run = stash._run_git  # noqa: SLF001
    new_oid = git_repository.run_git(worktree, "rev-parse", "HEAD").stdout.strip()

    def fake_run(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["update-ref", "-d", ref]:
            git_repository.run_git(cwd, "update-ref", ref, new_oid)
        return original_run(args, cwd)

    monkeypatch.setattr(stash, "_run_git", fake_run)

    assert stash.drop(ref, cwd=worktree) == 1
    assert git_repository.run_git(worktree, "rev-parse", ref).stdout.strip() == new_oid


def test_drop_removes_shared_stash_by_identifier(tmp_path: pathlib.Path) -> None:
    repo = _make_repository(tmp_path)
    (repo / "untracked.txt").write_text("temporary\n", encoding="utf-8")
    git_repository.run_git(repo, "stash", "push", "--include-untracked")

    result = _drop(repo, "stash@{0}")

    assert result.returncode == 0, result.stderr
    assert git_repository.run_git(repo, "rev-parse", "--verify", "refs/stash", check=False).returncode != 0


def _gc(worktree: pathlib.Path) -> None:
    git_repository.run_git(worktree, "reflog", "expire", "--expire=now", "--expire-unreachable=now", "--all")
    git_repository.run_git(worktree, "gc", "--prune=now")


def _assert_restored(worktree: pathlib.Path, source: str, marker: str) -> None:
    git_repository.run_git(worktree, "stash", "apply", "--index", source)
    assert git_repository.run_git(worktree, "show", ":state.txt").stdout == f"{marker}-staged\n"
    assert (worktree / "state.txt").read_text(encoding="utf-8") == f"{marker}-unstaged\n"
    assert (worktree / "untracked.txt").read_text(encoding="utf-8") == f"{marker}-untracked\n"


def test_same_label_main_and_linked_survive_gc_fetch_and_restore(tmp_path: pathlib.Path) -> None:
    repo, first, second = _make_worktrees(tmp_path)
    remote = tmp_path / "remote.git"
    git_repository.run_git(repo, "clone", "--bare", str(repo), str(remote))
    for worktree, marker in ((repo, "main"), (first, "linked")):
        _make_changes(worktree, marker)
        saved = _save(worktree, "same")
        assert saved.returncode == 0, saved.stderr
        assert saved.stdout.strip() == "refs/worktree/same"
        assert not saved.stderr
    _gc(second)
    for worktree, marker in ((repo, "main"), (first, "linked")):
        git_repository.run_git(worktree, "fetch", str(remote), "main")
        git_repository.run_git(worktree, "pull", "--ff-only", str(remote), "main")
        _assert_restored(worktree, "refs/worktree/same", marker)


def test_drop_partial_failure_can_retry_without_losing_protection(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, first, second = _make_worktrees(tmp_path)
    (repo / "existing.txt").write_text("existing\n", encoding="utf-8")
    git_repository.run_git(repo, "stash", "push", "--include-untracked")
    existing = git_repository.run_git(repo, "rev-parse", "refs/stash").stdout.strip()
    for worktree, marker in ((repo, "main"), (first, "linked")):
        _make_changes(worktree, marker)
        assert _save(worktree, "same").returncode == 0
    ref = "refs/worktree/same"
    shared = git_repository.run_git(repo, "for-each-ref", "--format=%(refname)", "refs/atk/worktree-stash/main/").stdout.strip()
    original_run = stash._run_git  # noqa: SLF001

    def fail_delete(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["update-ref", "-d", shared]:
            return subprocess.CompletedProcess(args, 1, "", "injected protection deletion failure")
        return original_run(args, cwd)

    with monkeypatch.context() as patcher:
        patcher.setattr(stash, "_run_git", fail_delete)
        assert stash.drop(ref, cwd=repo) == 1
    error = capsys.readouterr().err
    assert ref in error and shared in error
    _gc(second)
    _assert_restored(repo, shared, "main")
    assert _drop(repo, ref).returncode == 0
    assert git_repository.run_git(repo, "for-each-ref", "--format=%(refname)", "refs/atk/worktree-stash/main/").stdout == ""
    _assert_restored(first, ref, "linked")
    assert git_repository.run_git(repo, "rev-parse", "refs/stash").stdout.strip() == existing
    assert git_repository.run_git(repo, "show", "stash@{0}^3:existing.txt").stdout == "existing\n"


@pytest.mark.parametrize(("operation", "timed_out"), [("save", "show-ref"), ("drop", "update-ref")])
def test_git_timeout_is_not_reported_as_lock_failure(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    timed_out: str,
) -> None:
    repo = _make_repository(tmp_path)
    _make_changes(repo, "kept")
    if operation == "drop":
        assert stash.save("kept", cwd=repo, clear=False) == 0
        capsys.readouterr()
    launch = git_command._launch

    def stalled(command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[bytes]:
        if timed_out in command:
            raise process_tree.CommandTimeoutError(command, 30)
        return launch(command, **kwargs)

    monkeypatch.setattr(git_command, "_launch", stalled)
    result = stash.save("kept", cwd=repo) if operation == "save" else stash.drop("refs/worktree/kept", cwd=repo)

    error = capsys.readouterr().err
    assert result == 1
    assert "gitが時間上限の30秒に達した" in error and "ロック" not in error
    assert (repo / "untracked.txt").read_text(encoding="utf-8") == "kept-untracked\n"


@pytest.mark.parametrize("operation", ["save", "drop"])
@pytest.mark.parametrize(
    "error", [process_tree.CommandTimeoutError(["git"], 30), OSError("起動できない")], ids=["timeout", "launch"]
)
def test_unconfirmed_queue_repository_is_left_unchanged(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    error: OSError,
) -> None:
    repo = _make_repository(tmp_path, "private-notes")
    ref = "refs/worktree/kept"
    _make_changes(repo, "kept")
    if operation == "drop":
        assert stash.save("kept", cwd=repo, clear=False) == 0
        capsys.readouterr()
    state = (git_repository.git_output(repo, "status", "--short"), git_repository.git_output(repo, "for-each-ref"))
    launch = git_command._launch
    failed = False

    def stalled_once(command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal failed
        if "--git-common-dir" in command and not failed:
            failed = True
            raise error
        return launch(command, **kwargs)

    monkeypatch.setattr(git_command, "_launch", stalled_once)
    result = (
        stash.save("kept", cwd=repo, private_notes=repo)
        if operation == "save"
        else stash.drop(ref, cwd=repo, private_notes=repo)
    )

    assert failed and result == 1
    message = capsys.readouterr().err
    assert "対象がprivate-notesかを確かめられない" in message and "次の操作: " in message
    assert (git_repository.git_output(repo, "status", "--short"), git_repository.git_output(repo, "for-each-ref")) == state
