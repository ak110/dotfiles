import pathlib

import pytest

from agent_toolkit._hooks import stop_session
from agent_toolkit._hooks.background_tasks import is_pending_async_work
from agent_toolkit._testing.background_tasks_support import (
    _assistant_entry,
    _attachment_task_notification_entry,
    _bash_no_bg,
    _user_async_launched_entry,
    _user_entry,
    _user_task_notification_entry,
)
from agent_toolkit._testing.helpers import _write_transcript

_TEXT = "作業途中です。"


class TestIsPendingAsyncWork:
    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
    def test_notification_status_variants_count_as_completed(self, tmp_path: pathlib.Path, status: str):
        entries = [
            _user_entry("hello"),
            _user_async_launched_entry("toolu_a"),
            _user_task_notification_entry("toolu_a", status=status),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    def test_sidechain_async_launched_is_ignored(self, tmp_path: pathlib.Path):
        entries = [
            _user_entry("hello"),
            _user_async_launched_entry("toolu_a", sidechain=True),
            _user_entry("続き"),
            _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
        ]
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is False

    @pytest.mark.parametrize(
        ("pending_entries", "expected"),
        [
            (
                [
                    _user_async_launched_entry("toolu_a"),
                    _attachment_task_notification_entry("toolu_a"),
                ],
                False,
            ),
            (
                [
                    _user_async_launched_entry("toolu_old"),
                    _user_async_launched_entry("toolu_new"),
                    _user_task_notification_entry("toolu_old"),
                    _attachment_task_notification_entry("toolu_new"),
                ],
                False,
            ),
            (
                [
                    _user_async_launched_entry("toolu_a"),
                    _attachment_task_notification_entry("toolu_a", command_mode="prompt"),
                ],
                True,
            ),
            (
                [
                    _user_async_launched_entry("toolu_a"),
                    _attachment_task_notification_entry("toolu_a", sidechain=True),
                ],
                True,
            ),
            (
                [
                    _user_async_launched_entry("toolu_a"),
                    {"type": "attachment", "attachment": "not-a-dict"},
                ],
                True,
            ),
            (
                [
                    _user_async_launched_entry("toolu_a"),
                    {
                        "type": "attachment",
                        "attachment": {"commandMode": "task-notification", "prompt": None},
                    },
                ],
                True,
            ),
        ],
    )
    def test_attachment_task_notification(self, tmp_path: pathlib.Path, pending_entries: list[dict], expected: bool):
        entries: list[dict] = [_user_entry("hello")]
        entries.extend(pending_entries)
        entries.append(_user_entry("続き"))
        entries.append(_assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]))
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is expected


def test_unresolved_completion_log_redacts_before_truncating(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    detail = "z" * 400 + " https://" + "A" * 45 + "@example.org token=synthetic-secret-0123"
    entry = _user_entry("<task-notification><status>completed</status><summary>" + detail + "</summary></task-notification>")
    t = _write_transcript(tmp_path, [_user_entry("hello"), entry])
    is_pending_async_work(str(t), "S1", session_state=None)

    saved = stop_session.stop_log_path("S1").read_text(encoding="utf-8")
    assert "task_notification_unresolved" in saved
    assert "A" * 10 not in saved and "synthetic-secret" not in saved
