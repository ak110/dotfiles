from __future__ import annotations

import concurrent.futures
import pathlib
import subprocess
import threading
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import git_sync, sync_record
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import REAL_GIT_CPU, reject_pushes
from agent_toolkit._testing.wi_entry_files import write_awi

pytestmark = REAL_GIT_CPU

_FILENAME = "20261125-090001-001.md"
_OLD = "以前の診断"


@pytest.fixture(name="clones")
def _clones(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    write_awi(notes, _FILENAME)
    git_repository.commit_all(notes, "base")
    git_repository.run_git(notes, "push", "--quiet", "--set-upstream", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return remote, notes


def _commit(notes: pathlib.Path, name: str) -> None:
    (notes / name).write_text(name, encoding="utf-8")
    git_repository.commit_all(notes, name)


def _atk(tmp_path: pathlib.Path, *args: str) -> int:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", *args], home=tmp_path)
    return result.value.code if isinstance(result.value.code, int) else 1


def _claim(tmp_path: pathlib.Path, _notes: pathlib.Path) -> None:
    assert _atk(tmp_path, "start-processing", "--target-repo=github.com/example/repo", _FILENAME) == 0


def _mutate(_tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    with sync.Storage().mutation(notes, push_pending=True) as mutation:
        (notes / "new.md").write_text("new", encoding="utf-8")
        mutation.commit("new", ["new.md"])


def _guard(_tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    with sync.Storage().mutation(notes, push_pending=True) as mutation:
        (notes / "new.md").write_text("new", encoding="utf-8")
        mutation.commit_guarded("new", ["new.md"], lambda: None)


def _background(_tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    assert background_sync.run(notes)


def _pull(tmp_path: pathlib.Path, _notes: pathlib.Path) -> None:
    assert _atk(tmp_path, "pull") == 0


@pytest.mark.parametrize(
    ("state", "step"),
    [("failed", "fetch"), ("retry-pending", "send"), ("recovery-required", "fetch"), ("failed", None)],
    ids=["fetch", "send", "recovery", "previous-version"],
)
@pytest.mark.parametrize("operation", [_claim, _mutate, _guard, _background, _pull])
def test_every_successful_sync_clears_the_previous_failure(
    clones: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    operation: Callable[[pathlib.Path, pathlib.Path], None],
    state: str,
    step: sync_record.Step | None,
) -> None:
    _remote, notes = clones
    sync_record.write(notes, state, fetched_at=1.0, reason=_OLD, step=step)

    operation(tmp_path, notes)

    assert not background_sync.warn_if_unhealthy(notes)
    assert _OLD not in capsys.readouterr().err
    record = background_sync.read_status(notes)
    assert record["state"] == "synced"
    fetched = sync.last_pull_time(notes)
    assert fetched is not None and fetched > 1.0 and fetched == record["last_fetch"]
    assert not background_sync.fetch_is_stale(notes)


def test_failed_send_stays_visible_after_successful_fetch_until_it_is_sent(
    clones: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, notes = clones
    monkeypatch.setattr(git_sync, "_REMOTE_PUSH_RETRY_DELAYS", ())
    _commit(notes, "mine.md")
    reject_pushes(remote, "protected branch hook declined", times=99)

    assert _atk(tmp_path, "commit") == 1
    shown = capsys.readouterr().err
    assert "protected branch hook declined" in shown and "同期が未回復" not in shown
    monkeypatch.setattr(sync_record, "_shown_reasons", {})
    before = sync.last_pull_time(notes)

    assert _atk(tmp_path, "pull") == 0
    assert "同期が未回復" in capsys.readouterr().err
    record = background_sync.read_status(notes)
    assert (record["state"], record["step"]) == ("failed", "send")
    after = sync.last_pull_time(notes)
    assert after is not None and after != before
    assert not background_sync.fetch_is_stale(notes)

    reject_pushes(remote, "", times=0)
    assert _atk(tmp_path, "commit") == 0
    assert "同期が未回復" not in capsys.readouterr().err
    assert background_sync.read_status(notes)["state"] == "synced"


def test_unsaved_change_shown_by_pull_is_recorded_and_not_warned_again(
    clones: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, notes = clones
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(peer))
    _commit(peer, "shared.md")
    git_repository.run_git(peer, "push", "--quiet")
    (notes / "shared.md").write_text("未保存", encoding="utf-8")

    assert _atk(tmp_path, "pull") == 1

    shown = capsys.readouterr().err
    assert "未保存の変更があるため" in shown and "同期が未回復" not in shown
    record = background_sync.read_status(notes)
    assert (record["state"], record["step"]) == ("recovery-required", "fetch")


@pytest.mark.parametrize("operation", ["fetch", "push"])
@pytest.mark.parametrize("foreground", [True, False])
def test_failure_of_an_earlier_background_transfer_does_not_undo_a_later_success(
    clones: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch, operation: str, foreground: bool
) -> None:
    _remote, notes = clones
    _commit(notes, "mine.md")
    waiting, release = threading.Event(), threading.Event()
    git_run = background_sync.git.run
    worker_thread: list[int] = []

    def fail_after_foreground(args, *positional, **kwargs):
        if args[0] == operation and threading.get_ident() in worker_thread:
            waiting.set()
            assert release.wait(30)
            raise subprocess.CalledProcessError(128, args, stderr="認証に失敗")
        return git_run(args, *positional, **kwargs)

    def work() -> bool | None:
        worker_thread.append(threading.get_ident())
        return background_sync.run(notes)

    monkeypatch.setattr(background_sync.git, "run", fail_after_foreground)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(work)
        try:
            assert waiting.wait(30)
            if foreground:
                sync.synchronize(notes)
        finally:
            release.set()
        assert worker.result() is foreground

    record = background_sync.read_status(notes)
    assert record["state"] == ("synced" if foreground else "failed")
    assert background_sync.warn_if_unhealthy(notes) is not foreground
