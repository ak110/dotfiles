"""_process_loop_log モジュールの単体テスト。

排他ロック分岐・ローテーション動作・環境変数が無効な状態でのno-opを検証する。
"""

import pathlib

import pytest

from agent_toolkit._atk.wi import process_loop_log as _process_loop_log


@pytest.fixture(autouse=True)
def _redirect_state_home(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))


@pytest.fixture(autouse=True)
def _enable_autonomous_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """各テストを始める際に`AGENT_TOOLKIT_PROCESS_LOOP_SESSION=1`を設定する（`TestNoop`では個別に上書きする）。"""
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", raising=False)


def test_append_accumulates_one_line_per_event_and_creates_the_directory() -> None:
    assert not _process_loop_log.log_path().parent.exists()
    _process_loop_log.append("loop_iter_start", count=3)
    _process_loop_log.append("session_end", elapsed_sec=12.5)
    lines = _process_loop_log.log_path().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "event=loop_iter_start" in lines[0] and "count=3" in lines[0]
    assert "event=session_end" in lines[1] and "elapsed_sec=12.5" in lines[1]


@pytest.mark.parametrize(
    ("session_env", "session_id", "written"),
    [(None, "parent", False), ("0", "parent", False), ("1", "nested", False), ("1", "parent", True)],
    ids=["unset", "falsy", "nested-session", "same-session"],
)
def test_append_writes_only_in_the_orchestrator_session(monkeypatch, session_env, session_id, written) -> None:
    """`AGENT_TOOLKIT_PROCESS_LOOP_SESSION`が`1`でない、または別の会話のIDからはログを作らない。 pyfltr: allow-comment"""
    if session_env is None:
        monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION")
    else:
        monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", session_env)
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "parent")
    _process_loop_log.append("subagent_start", session_id=session_id)
    assert _process_loop_log.log_path().exists() is written


class TestRotation:
    def test_rotates_when_max_bytes_exceeded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_process_loop_log, "_MAX_BYTES", 10)
        _process_loop_log.append("first", count=1)
        _process_loop_log.append("second", count=2)
        rotated = _process_loop_log.log_path().with_suffix(".log.1")
        assert rotated.exists()
        assert "event=first" in rotated.read_text(encoding="utf-8")
        assert "event=second" in _process_loop_log.log_path().read_text(encoding="utf-8")
