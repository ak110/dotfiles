import json
import pathlib
import time
import types

import pytest

from agent_toolkit._hooks import transcript_scan as _transcript_scan
from agent_toolkit._hooks.background_tasks import is_pending_async_work
from agent_toolkit._testing.background_tasks_support import (
    _assistant_entry,
    _assistant_sendmessage_entry,
    _attachment_task_notification_entry,
    _bash_no_bg,
    _user_entry,
    _user_sendmessage_bg_resume_current_entry,
    _user_sendmessage_bg_resume_entry,
    _user_task_notification_entry,
)
from agent_toolkit._testing.helpers import _write_transcript

_TEXT = "作業途中です。"


class TestIsPendingAsyncWork:
    def test_missing_transcript_returns_false(self):
        assert is_pending_async_work("/nonexistent/transcript.jsonl", "", session_state=None) is False

    @pytest.mark.usefixtures("real_end_turn_wait")
    def test_race_with_late_end_turn_flush(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
        t = _write_transcript(
            tmp_path,
            [
                _user_entry("hello"),
                _assistant_entry(
                    [{"type": "tool_use", "id": "x", "name": "Bash", "input": {"command": "x", "run_in_background": True}}],
                    msg_id="msg_prev",
                    stop_reason="tool_use",
                ),
            ],
        )
        appended = False

        def append_end_turn_on_first_poll(_seconds: float) -> None:
            nonlocal appended
            if not appended:
                appended = True
                with t.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(_assistant_entry([{"type": "text", "text": _TEXT}])) + "\n")

        monkeypatch.setattr(
            _transcript_scan,
            "time",
            types.SimpleNamespace(monotonic=time.monotonic, sleep=append_end_turn_on_first_poll),
        )

        assert is_pending_async_work(str(t), "", session_state=None) is False
        assert appended

    def test_sendmessage_bg_resume_detected(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            _user_sendmessage_bg_resume_entry("toolu_sm1"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is True

    def test_sendmessage_bg_resume_completed_by_notification(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            _user_sendmessage_bg_resume_entry("toolu_sm1"),
            _user_task_notification_entry("toolu_sm1"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_sendmessage_bg_resume_completed_by_attachment_notification(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            _user_sendmessage_bg_resume_entry("toolu_sm1"),
            _attachment_task_notification_entry("toolu_sm1"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_sendmessage_bg_resume_str_content_detected(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            _user_sendmessage_bg_resume_entry("toolu_sm1", text_format="str"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is True

    def test_sendmessage_bg_resume_current_format_detected(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            _user_sendmessage_bg_resume_current_entry("toolu_sm1"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is True

    def test_sendmessage_bg_resume_current_format_completed_by_notification(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            _user_sendmessage_bg_resume_current_entry("toolu_sm1"),
            _user_task_notification_entry("toolu_sm1"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_sendmessage_bg_resume_legacy_marker_with_tool_use_result_detected(self, tmp_path: pathlib.Path):
        entry = _user_sendmessage_bg_resume_entry("toolu_sm1")
        entry["toolUseResult"] = {"success": True, "message": "Agent received your message."}
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            entry,
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is True

    @pytest.mark.parametrize(
        ("resume_text", "expected"),
        [
            ("Agent aecb02dc74cf84e99 resumed from transcript in the background with your message.", True),
            ("Resuming agent aecb02dc74cf84e99", False),
        ],
    )
    def test_sendmessage_bg_resume_non_string_resumed_agent_id(self, tmp_path: pathlib.Path, resume_text: str, expected: bool):
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            _user_sendmessage_bg_resume_current_entry("toolu_sm1", resumed_agent_id=None, resume_text=resume_text),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is expected

    def test_sendmessage_bg_resume_current_format_without_sendmessage_call_returns_false(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _assistant_entry(
                [{"type": "tool_use", "id": "toolu_read1", "name": "Read", "input": {"file_path": "/tmp/x"}}],
                stop_reason="tool_use",
            ),
            _user_sendmessage_bg_resume_current_entry("toolu_read1"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_sendmessage_sync_only_returns_false(self, tmp_path: pathlib.Path):
        sync_result_entry = {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_sm1",
                        "content": [{"type": "text", "text": "Agent received your message."}],
                    }
                ],
            },
        }
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1"),
            sync_result_entry,
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_marker_in_other_tool_result_without_sendmessage_call_returns_false(self, tmp_path: pathlib.Path):
        marker_in_read_result = {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_read1",
                        "content": [
                            {
                                "type": "text",
                                "text": "File content: resumed from transcript in the background with your message.",
                            }
                        ],
                    }
                ],
            },
        }
        entries = [
            _user_entry("hello"),
            _assistant_entry(
                [{"type": "tool_use", "id": "toolu_read1", "name": "Read", "input": {"file_path": "/tmp/x"}}],
                stop_reason="tool_use",
            ),
            marker_in_read_result,
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_sidechain_sendmessage_bg_resume_is_ignored(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _assistant_sendmessage_entry("toolu_sm1", sidechain=True),
            _user_sendmessage_bg_resume_entry("toolu_sm1", sidechain=True),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False
