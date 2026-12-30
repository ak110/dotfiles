import json
import os
import subprocess
import time
from pathlib import Path

import filelock
import pytest

from pytools._internal import common, prune_codex_sessions, prune_installation

_OLD = time.time() - 61 * 86_400
_RECENT = time.time() - 59 * 86_400
_ID_OLD = "01a22a59-6ac1-7742-bfc6-0df3fce52c49"
_ID_ARCHIVED = "01a22a5a-b233-72d3-9952-9f344ae6b8d9"
_ID_NEW = "01a22a5b-2522-7102-9bfe-2edb2893bf84"


def _recorder(started: list[str]):
    def start(option: str) -> int:
        started.append(option)
        return 1

    return start


def _rollout(directory: Path, session_id: str, mtime: float | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"rollout-2026-09-01T10-00-00-{session_id}.jsonl"
    path.write_text("{}\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _isolate(tmp_path, monkeypatch, *, codex: bool = True) -> Path:
    home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(prune_codex_sessions, "_state_directory", lambda: tmp_path / "state")
    monkeypatch.setattr(
        prune_codex_sessions.codex_runtime, "find_runtime_launcher", lambda: Path("/fixture/codex") if codex else None
    )
    return home


def _fake_delete(monkeypatch, failing: frozenset[str] = frozenset()) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(command, **_kwargs):
        calls.append(command)
        code = 1 if command[-1] in failing else 0
        return subprocess.CompletedProcess(command, code, "", "Error: failed to delete session" if code else "")

    monkeypatch.setattr(common, "run_subprocess", run)
    return calls


def test_expired_sessions_selects_old_rollouts_by_mtime(tmp_path, monkeypatch):
    home = _isolate(tmp_path, monkeypatch)
    old = _rollout(home / "sessions/2026/09/01", _ID_OLD, _OLD)
    archived = _rollout(home / "archived_sessions", _ID_ARCHIVED, _OLD)
    _rollout(home / "sessions/2026/09/01", _ID_NEW, _RECENT)
    (home / "sessions/2026/09/01/rollout-broken.jsonl").write_text("", encoding="utf-8")
    assert set(prune_codex_sessions.expired_sessions()) == {(_ID_OLD, old), (_ID_ARCHIVED, archived)}


def test_delete_expired_uses_official_command_and_continues_after_failure(tmp_path, monkeypatch):
    home = _isolate(tmp_path, monkeypatch)
    _rollout(home / "sessions", _ID_OLD, _OLD)
    _rollout(home / "archived_sessions", _ID_ARCHIVED, _OLD)
    _rollout(home / "sessions", _ID_NEW)
    calls = _fake_delete(monkeypatch, failing=frozenset({_ID_OLD}))
    result, deleted, detail = prune_codex_sessions.delete_expired()
    assert sorted(calls) == sorted(
        [["/fixture/codex", "delete", "--force", _ID_OLD], ["/fixture/codex", "delete", "--force", _ID_ARCHIVED]]
    )
    assert result is prune_codex_sessions.Result.FAILED
    assert deleted == 1
    assert _ID_OLD in detail


def test_delete_expired_defers_the_rest_after_the_budget(tmp_path, monkeypatch):
    home = _isolate(tmp_path, monkeypatch)
    _rollout(home / "sessions", _ID_OLD, _OLD)
    calls = _fake_delete(monkeypatch)
    result, deleted, detail = prune_codex_sessions.delete_expired(budget_seconds=0)
    assert (result, deleted, calls) == (prune_codex_sessions.Result.DEFERRED, 0, [])
    assert "1件" in detail


def test_delete_expired_does_not_start_a_delete_that_could_exceed_the_budget(tmp_path, monkeypatch):
    home = _isolate(tmp_path, monkeypatch)
    _rollout(home / "sessions", _ID_OLD, _OLD)
    calls = _fake_delete(monkeypatch)
    budget = prune_codex_sessions._DELETE_TIMEOUT_SECONDS + 1
    monkeypatch.setattr(prune_codex_sessions.time, "monotonic", iter([0.0, 2.0]).__next__)
    result, _deleted, _detail = prune_codex_sessions.delete_expired(budget_seconds=budget)
    assert (result, calls) == (prune_codex_sessions.Result.DEFERRED, [])


def test_failure_is_reported_even_when_the_budget_also_runs_out(tmp_path, monkeypatch):
    home = _isolate(tmp_path, monkeypatch)
    _rollout(home / "sessions", _ID_OLD, _OLD)
    _rollout(home / "archived_sessions", _ID_ARCHIVED, _OLD)
    calls = _fake_delete(monkeypatch, failing=frozenset({_ID_OLD}))
    timeout = prune_codex_sessions._DELETE_TIMEOUT_SECONDS
    monkeypatch.setattr(prune_codex_sessions.time, "monotonic", iter([0.0, 0.0, timeout]).__next__)
    result, _deleted, detail = prune_codex_sessions.delete_expired(budget_seconds=timeout + 1)
    assert calls == [["/fixture/codex", "delete", "--force", _ID_OLD]]
    assert result is prune_codex_sessions.Result.FAILED
    assert "残り1件" in detail


def test_maintain_records_result_and_skips_while_running(tmp_path, monkeypatch):
    home = _isolate(tmp_path, monkeypatch)
    _rollout(home / "sessions", _ID_OLD, _OLD)
    calls = _fake_delete(monkeypatch)
    lock = prune_codex_sessions._lock_path()
    lock.parent.mkdir(parents=True)
    with filelock.FileLock(str(lock)):
        prune_codex_sessions.maintain()
    assert not calls
    assert not prune_codex_sessions.record_path().exists()
    prune_codex_sessions.maintain()
    assert len(calls) == 1
    record = prune_codex_sessions._read_record()
    assert record is not None
    assert (record.result, record.deleted) == (prune_codex_sessions.Result.COMPLETED, 1)


def test_run_starts_detached_process_and_warns_previous_failure(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    started: list[str] = []
    monkeypatch.setattr(prune_installation, "start_detached_post_apply", _recorder(started))
    prune_codex_sessions._write_record(prune_codex_sessions.Result.FAILED, 0, "1件の削除に失敗")
    outcome = prune_codex_sessions.run()
    assert started == [prune_codex_sessions.INTERNAL_OPTION]
    assert outcome.failure is None
    assert any("1件の削除に失敗" in notice.message for notice in outcome.notices)


def test_run_without_codex_does_not_start(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch, codex=False)
    started: list[str] = []
    monkeypatch.setattr(prune_installation, "start_detached_post_apply", _recorder(started))
    assert not prune_codex_sessions.run().notices
    assert not started


def test_run_logs_previous_completed_and_deferred_results(tmp_path, monkeypatch, caplog):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(prune_installation, "start_detached_post_apply", _recorder([]))
    caplog.set_level("INFO", logger=prune_codex_sessions.__name__)
    prune_codex_sessions._write_record(prune_codex_sessions.Result.DEFERRED, 3, "残り5件は次回の更新で削除する")
    assert not prune_codex_sessions.run().notices
    assert "3件削除、残り5件は次回の更新で削除する" in caplog.text


def test_delete_expired_keeps_session_resumed_while_waiting(tmp_path, monkeypatch):
    home = _isolate(tmp_path, monkeypatch)
    first = _rollout(home / "sessions", _ID_OLD, _OLD)
    resumed = _rollout(home / "archived_sessions", _ID_ARCHIVED, _OLD)
    calls: list[str] = []

    def delete(command, **_kwargs):
        calls.append(command[-1])
        first.unlink()
        os.utime(resumed)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(common, "run_subprocess", delete)
    result, deleted, _detail = prune_codex_sessions.delete_expired()
    assert (result, deleted, calls) == (prune_codex_sessions.Result.COMPLETED, 1, [_ID_OLD])


@pytest.mark.parametrize("deleted", [None, "3", 1.5, True, -1])
def test_invalid_deleted_count_reports_unreadable_record(tmp_path, monkeypatch, deleted):
    _isolate(tmp_path, monkeypatch, codex=False)
    path = prune_codex_sessions.record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"result": "completed", "finished_at": "2026-01-01", "deleted": deleted, "detail": ""}), encoding="utf-8"
    )
    outcome = prune_codex_sessions.run()
    assert len(outcome.notices) == 1
    assert outcome.notices[0].log == path


def test_session_prune_skips_recent_success_only_on_automatic_updates(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(prune_installation, "start_detached_post_apply", _recorder(started))
    monkeypatch.delenv("UPDATE_DOTFILES_PUBLISHED_HEAD", raising=False)
    monkeypatch.delenv("UPDATE_DOTFILES_FORCE_PRUNE", raising=False)
    prune_codex_sessions.maintain()
    prune_codex_sessions.run()
    assert started == [prune_codex_sessions.INTERNAL_OPTION]
    monkeypatch.setenv("UPDATE_DOTFILES_PUBLISHED_HEAD", "a" * 40)
    prune_codex_sessions.run()
    assert len(started) == 1
    monkeypatch.setenv("UPDATE_DOTFILES_FORCE_PRUNE", "1")
    prune_codex_sessions.run()
    assert len(started) == 2
    monkeypatch.delenv("UPDATE_DOTFILES_FORCE_PRUNE")
    path = prune_codex_sessions.record_path()
    record = json.loads(path.read_text(encoding="utf-8"))
    for index, change in enumerate(
        [{"result": "deferred"}, {"result": "failed"}, {"finished_at": "bad"}, {"finished_at": "2001-01-01T00:00:00+00:00"}],
        start=3,
    ):
        path.write_text(json.dumps(record | change), encoding="utf-8")
        prune_codex_sessions.run()
        assert len(started) == index
