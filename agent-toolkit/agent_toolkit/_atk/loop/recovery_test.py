"""点検のための記録や待機が一度壊れても、次の点検へ進むことを確かめる。  pyfltr: allow-comment"""

import pathlib
import subprocess
from unittest.mock import Mock

import pytest

from agent_toolkit._atk.loop import retention, sessions


def test_waiter_restarts_after_failed_child(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 100.0
    monkeypatch.setattr(sessions.time, "time", lambda: clock)
    start = Mock()
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(sessions.children, "argv", lambda args: args)
    monkeypatch.setattr(sessions.children, "environment", lambda *_args, **_kwargs: {})
    waiter = sessions.Waiter(tmp_path / "wait.log")
    waiter.poll("current", True)
    failed = start.return_value
    failed.poll.return_value = failed.returncode = 1
    assert waiter.poll("current", True)
    assert not waiter.busy()
    clock += 30
    start.return_value = Mock()
    start.return_value.poll.return_value = None
    waiter.poll("current", True)
    assert waiter.busy() and start.call_count == 2


def test_retention_retries_after_unreadable_registration(tmp_path: pathlib.Path) -> None:
    lane = tmp_path / "lanes" / "finished"
    lane.mkdir(parents=True)
    (lane / "report").write_text("完了", encoding="utf-8")
    now = lane.stat().st_mtime + retention.RETENTION_SECONDS + 100
    assert not retention.sweep(tmp_path, now, [], None, pytest.fail)
    assert lane.exists()
    assert lane in retention.sweep(tmp_path, now, [], set(), pytest.fail)
    assert not lane.exists()
