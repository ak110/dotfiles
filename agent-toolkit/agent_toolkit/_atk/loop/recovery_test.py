"""点検のための記録や待機が一度壊れても、次の点検へ進むことを確かめる。  pyfltr: allow-comment"""

import errno
import pathlib
import subprocess
from unittest.mock import MagicMock, Mock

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


@pytest.mark.parametrize("stage", ["mkdir", "open", "spawn"])
def test_waiter_retries_an_initial_launch_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stage: str
) -> None:
    clock = 100.0
    monkeypatch.setattr(sessions.time, "time", lambda: clock)
    monkeypatch.setattr(sessions.children, "argv", lambda args: args)
    monkeypatch.setattr(sessions.children, "environment", lambda *_args, **_kwargs: {})
    log = Mock(spec=pathlib.Path)
    stream = MagicMock()
    log.open.return_value = stream
    start = Mock()
    start.return_value.poll.return_value = None
    monkeypatch.setattr(sessions.subprocess, "Popen", start)
    failed = {"mkdir": log.parent.mkdir, "open": log.open, "spawn": start}[stage]
    failed.side_effect = FileNotFoundError(errno.ENOENT, f"合成の起動失敗: {stage}\n補足", "fixture-only-start-path")
    waiter = sessions.Waiter(log)

    assert not waiter.poll("current", True)
    assert not waiter.busy() and waiter.exit_code() is None
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("ERROR process-loop:") and f"合成の起動失敗: {stage}" in lines[0]
    assert "fixture-only-start-path" not in lines[0]
    if stage == "spawn":
        stream.__exit__.assert_called_once()
    failed.side_effect = None

    clock += sessions._RETRY_SECONDS - 1
    assert not waiter.poll("current", True)
    assert failed.call_count == 1
    clock += 1
    assert not waiter.poll("current", False)
    assert failed.call_count == 1
    assert not waiter.poll("current", True)
    assert waiter.busy() and failed.call_count == 2
    assert not waiter.poll("current", True)
    assert failed.call_count == 2
    assert capsys.readouterr().out == ""


def test_waiter_returns_only_the_preceding_completion_when_replacement_launch_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = 100.0
    monkeypatch.setattr(sessions.time, "time", lambda: clock)
    monkeypatch.setattr(sessions.children, "argv", lambda args: args)
    monkeypatch.setattr(sessions.children, "environment", lambda *_args, **_kwargs: {})
    previous = Mock(returncode=0)
    previous.poll.return_value = 0
    current = Mock()
    current.poll.return_value = None
    start = Mock(side_effect=[previous, FileNotFoundError("合成の再起動失敗"), current])
    monkeypatch.setattr(sessions.subprocess, "Popen", start)
    waiter = sessions.Waiter(tmp_path / "wait.log")

    assert not waiter.poll("current", True)
    assert waiter.poll("current", True)
    assert not waiter.busy() and waiter.exit_code() is None
    assert not waiter.poll("current", True)
    clock += sessions._RETRY_SECONDS
    assert not waiter.poll("current", True)
    assert waiter.busy() and start.call_count == 3


def test_waiter_keeps_started_child_if_log_close_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    log = Mock(spec=pathlib.Path)
    stream = MagicMock()
    stream.__exit__.side_effect = OSError("合成のログclose失敗")
    log.open.return_value = stream
    start = Mock()
    start.return_value.poll.return_value = None
    monkeypatch.setattr(sessions.subprocess, "Popen", start)
    monkeypatch.setattr(sessions.children, "argv", lambda args: args)
    monkeypatch.setattr(sessions.children, "environment", lambda *_args, **_kwargs: {})
    waiter = sessions.Waiter(log)

    with pytest.raises(OSError, match="ログclose失敗"):
        waiter.poll("current", True)
    assert waiter.busy() and waiter.not_before == 0.0
    assert not waiter.poll("current", True)
    start.assert_called_once()


def test_waiter_does_not_retry_unrelated_launch_preparation_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    log = Mock(spec=pathlib.Path)
    log.open.return_value = MagicMock()
    start = Mock()
    monkeypatch.setattr(sessions.subprocess, "Popen", start)
    monkeypatch.setattr(sessions.children, "argv", Mock(side_effect=OSError("子の起動とは異なる入力生成の障害")))
    waiter = sessions.Waiter(log)

    with pytest.raises(OSError, match="入力生成の障害"):
        waiter.poll("current", True)
    start.assert_not_called()
    assert waiter.not_before == 0.0 and not waiter.busy()


def test_retention_retries_after_unreadable_registration(tmp_path: pathlib.Path) -> None:
    lane = tmp_path / "lanes" / "finished"
    lane.mkdir(parents=True)
    (lane / "report").write_text("完了", encoding="utf-8")
    now = lane.stat().st_mtime + retention.RETENTION_SECONDS + 100
    assert not retention.sweep(tmp_path, now, [], None, pytest.fail)
    assert lane.exists()
    assert lane in retention.sweep(tmp_path, now, [], set(), pytest.fail)
    assert not lane.exists()
