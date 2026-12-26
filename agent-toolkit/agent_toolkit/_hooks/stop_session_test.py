import pathlib

import pytest

from agent_toolkit._hooks.stop_session import append_stop_log, parse_stop_session


@pytest.mark.parametrize("text", ["", "not json", "null", "[]", "1", '"x"'])
def test_input_without_a_session_is_approved(text: str) -> None:
    approved: list[bool] = []
    assert parse_stop_session(text, lambda: approved.append(True)) is None
    assert approved == [True]


class TestAppendStopLog:
    def test_skips_when_session_id_empty(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
        append_stop_log("", "approve_pending_async", {})
        assert not list(tmp_path.iterdir())

    def test_multiple_calls_append(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
        append_stop_log("session-y", "approve_no_env", {"last_tool": "Agent", "pending": 0})
        append_stop_log("session-y", "block_busy_loop", {})
        path = tmp_path / "claude-agent-toolkit-stop-session-y.log"
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert "decision=approve_no_env" in lines[0]
        assert "last_tool=Agent" in lines[0] and "pending=0" in lines[0]
        assert "decision=block_busy_loop" in lines[1]

    def test_rotates_when_max_bytes_exceeded(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
        append_stop_log("session-z", "first", {})

        append_stop_log("session-z", "second", {}, max_bytes=10)
        path = tmp_path / "claude-agent-toolkit-stop-session-z.log"
        rotated = tmp_path / "claude-agent-toolkit-stop-session-z.log.1"
        assert rotated.exists()
        assert "decision=first" in rotated.read_text(encoding="utf-8")
        assert "decision=second" in path.read_text(encoding="utf-8")
