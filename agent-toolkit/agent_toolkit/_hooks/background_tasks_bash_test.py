import pathlib

import pytest

from agent_toolkit._hooks.background_tasks import is_pending_async_work
from agent_toolkit._testing.background_tasks_support import (
    _assistant_entry,
    _bash_no_bg,
    _user_async_launched_entry,
    _user_background_bash_entry,
    _user_entry,
    _user_foreground_agent_entry,
    _user_task_notification_entry,
    _user_task_stop_success_entry,
)
from agent_toolkit._testing.helpers import _write_transcript

_TEXT = "作業途中です。"


class TestIsPendingAsyncWork:
    @pytest.mark.parametrize(
        ("pending_entries", "expected"),
        [
            ([_user_background_bash_entry("toolu_bash1")], True),
            (
                [
                    _user_background_bash_entry("toolu_bash1"),
                    _user_task_notification_entry("toolu_bash1"),
                ],
                False,
            ),
            (
                [
                    _user_background_bash_entry("repl_26ca82b1-0ac1-49a0-992e-513f9ae9fdc7"),
                    _user_task_notification_entry("repl_26ca82b1-0ac1-49a0-992e-513f9ae9fdc7"),
                ],
                False,
            ),
            (
                [
                    _user_async_launched_entry("toolu_ag1"),
                    _user_background_bash_entry("toolu_bash1"),
                    _user_task_notification_entry("toolu_ag1"),
                ],
                True,
            ),
        ],
    )
    def test_pending_background_bash(self, tmp_path: pathlib.Path, pending_entries: list[dict], expected: bool):
        entries: list[dict] = [_user_entry("hello")]
        entries.extend(pending_entries)
        entries.append(_user_entry("続き"))
        entries.append(_assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]))
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is expected

    def test_sidechain_background_bash_is_ignored(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _user_background_bash_entry("toolu_bash1", sidechain=True),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_task_stop_success_completes_background_bash(self, tmp_path: pathlib.Path) -> None:
        entries = [
            _user_background_bash_entry("toolu_bash1"),
            _user_task_stop_success_entry("bash-task-x"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_task_stop_for_other_id_keeps_background_bash_pending(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
        entries = [
            _user_background_bash_entry("toolu_bash1"),
            _user_task_stop_success_entry("bash-task-other"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "sess-stop-unresolved", session_state=None) is True
        log_path = tmp_path / "claude-agent-toolkit-stop-sess-stop-unresolved.log"
        assert "decision=task_notification_unresolved" in log_path.read_text(encoding="utf-8")

    def test_foreground_agent_is_not_tracked(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _user_foreground_agent_entry("toolu_a"),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False
