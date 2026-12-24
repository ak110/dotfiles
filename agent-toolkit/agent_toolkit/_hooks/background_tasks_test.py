import pathlib

import pytest

from agent_toolkit._hooks.background_tasks import is_pending_async_work, pending_async_status
from agent_toolkit._testing.background_tasks_support import (
    _assistant_entry,
    _bash_no_bg,
    _host_mcp_notice,
    _user_async_launched_entry,
    _user_entry,
    _user_task_notification_entry,
)
from agent_toolkit._testing.helpers import _write_transcript

_BACKGROUND_TASKS_OMITTED = object()


_QUOTED_NOTICE_PHRASES = (
    "moved to the background as task {task_id} and keeps running",
    "Command timed out and is now running in the background. ID: {task_id}",
    "Command did not complete within its 15s timeout and was moved to the background (ID: {task_id}).",
)


_TEXT = "作業途中です。"


def test_waiting_tool_does_not_count_as_running_background_task(tmp_path: pathlib.Path) -> None:
    path = str(_write_transcript(tmp_path, [_assistant_entry([{"type": "tool_use", "id": "cron", "name": "CronCreate"}])]))
    assert pending_async_status(path, "background-status", session_state=None) == "pending"
    assert (
        pending_async_status(
            path,
            "background-status",
            background_tasks=[{"id": "bg", "type": "local_bash", "status": "running"}],
            session_state=None,
        )
        == "pending-background"
    )


class TestIsPendingAsyncWork:
    @pytest.mark.parametrize(
        ("tool_block", "expected"),
        [
            ({"type": "tool_use", "id": "x", "name": "Agent", "input": {}}, True),
            ({"type": "tool_use", "id": "x", "name": "ScheduleWakeup", "input": {}}, True),
            pytest.param(
                {"type": "tool_use", "id": "x", "name": "CronCreate", "input": {}},
                True,
                id="CronCreate",
            ),
            ({"type": "tool_use", "id": "x", "name": "Monitor", "input": {}}, True),
            (
                {
                    "type": "tool_use",
                    "id": "x",
                    "name": "Bash",
                    "input": {"command": "x", "run_in_background": True},
                },
                True,
            ),
            (
                {
                    "type": "tool_use",
                    "id": "x",
                    "name": "Bash",
                    "input": {"command": "x", "run_in_background": False},
                },
                False,
            ),
            (
                {"type": "tool_use", "id": "x", "name": "Read", "input": {"file_path": "/tmp/x"}},
                False,
            ),
            (None, False),
        ],
    )
    def test_tool_use_kinds(self, tmp_path: pathlib.Path, tool_block: dict | None, expected: bool):
        content: list[dict] = [{"type": "text", "text": _TEXT}]
        if tool_block is not None:
            content.append(tool_block)
        t = _write_transcript(tmp_path, [_user_entry("hello"), _assistant_entry(content)])
        assert is_pending_async_work(str(t), "", session_state=None) is expected

    @pytest.mark.parametrize(
        ("pending_entries", "expected"),
        [
            ([], False),
            ([_user_async_launched_entry("toolu_bg1")], True),
            (
                [
                    _user_async_launched_entry("toolu_bg1"),
                    _user_task_notification_entry("toolu_bg1"),
                ],
                False,
            ),
            (
                [
                    _user_async_launched_entry("toolu_bg1"),
                    _user_async_launched_entry("toolu_bg2"),
                    _user_task_notification_entry("toolu_bg1"),
                ],
                True,
            ),
        ],
    )
    def test_pending_background_agent(self, tmp_path: pathlib.Path, pending_entries: list[dict], expected: bool):
        entries: list[dict] = [_user_entry("hello")]
        entries.extend(pending_entries)
        entries.append(_user_entry("続きをお願いします"))
        entries.append(
            _assistant_entry(
                [
                    {"type": "text", "text": _TEXT},
                    {"type": "tool_use", "id": "x", "name": "Read", "input": {"file_path": "/tmp/x"}},
                ]
            )
        )
        t = _write_transcript(tmp_path, entries)
        assert is_pending_async_work(str(t), "", session_state=None) is expected

    @pytest.mark.parametrize(
        ("background_tasks", "expected"),
        [
            ([], False),
            ([{"type": "teammate", "id": "team-1"}], False),
            ([{"type": "subagent", "status": "completed"}], True),
            ([{"type": "shell"}, {"type": "monitor"}, {"type": "workflow"}], True),
            ([{"type": "cloud session"}, {"type": "MCP task"}, {"type": "future-type"}], True),
            ([{"type": "teammate"}, {"type": "subagent"}], True),
            ([{}, {"type": ""}, {"type": 1}, "subagent", None], False),
            ({"type": "subagent"}, False),
        ],
        ids=[
            "empty",
            "teammate-only",
            "subagent-status-ignored",
            "known-types",
            "unknown-types",
            "mixed",
            "invalid-elements",
            "non-list",
        ],
    )
    def test_background_tasks_are_used_as_current_pending_state(
        self, tmp_path: pathlib.Path, background_tasks: object, expected: bool
    ) -> None:
        transcript = _write_transcript(tmp_path, [_user_entry("hello"), _assistant_entry([{"type": "text", "text": _TEXT}])])
        assert is_pending_async_work(str(transcript), "", background_tasks=background_tasks, session_state=None) is expected

    @pytest.mark.parametrize(
        ("record", "owner_agent_id", "expected"),
        [
            ({"pending_observation": True, "owner_agent_id": "main"}, "main", True),
            ({"pending_observation": False, "owner_agent_id": "main"}, "main", False),
            ({"pending_observation": True, "owner_agent_id": "child-1"}, "main", False),
            ({"pending_observation": True, "owner_agent_id": "child-1"}, "child-1", True),
        ],
    )
    def test_pending_agents_server_observation_is_owned_by_the_caller(
        self,
        tmp_path: pathlib.Path,
        record: dict[str, object],
        owner_agent_id: str,
        expected: bool,
    ) -> None:
        transcript = _write_transcript(tmp_path, [_user_entry("hello"), _assistant_entry([{"type": "text", "text": _TEXT}])])
        session_state = {"agents_server_sessions": {"remote-session": record}}

        assert (
            is_pending_async_work(
                str(transcript),
                "",
                background_tasks=[],
                session_state=session_state,
                owner_agent_id=owner_agent_id,
            )
            is expected
        )

    @pytest.mark.parametrize(
        ("background_tasks", "payload_pending", "payload_authoritative"),
        [
            pytest.param(_BACKGROUND_TASKS_OMITTED, False, False, id="omitted"),
            pytest.param({"type": "subagent"}, False, False, id="non-list"),
            pytest.param([], False, True, id="empty"),
            pytest.param([{"type": "teammate"}], False, True, id="teammate-only"),
            pytest.param([{}, {"type": ""}, {"type": 1}, "subagent", None], False, False, id="invalid-list"),
            pytest.param([{"type": "subagent"}], True, True, id="non-teammate"),
            pytest.param([{}, {"type": "subagent"}], True, False, id="mixed"),
        ],
    )
    @pytest.mark.parametrize("transcript_pending", [False, True], ids=["transcript-clear", "transcript-pending"])
    @pytest.mark.parametrize("last_tool_pending", [False, True], ids=["last-tool-clear", "last-tool-pending"])
    def test_pending_sources_decision_table(
        self,
        tmp_path: pathlib.Path,
        background_tasks: object,
        payload_pending: bool,
        payload_authoritative: bool,
        transcript_pending: bool,
        last_tool_pending: bool,
    ) -> None:
        entries = [_user_entry("hello")]
        if transcript_pending:
            entries.extend([_user_async_launched_entry("toolu_bg1"), _user_entry("続き")])
        final_content: list[dict[str, object]] = [{"type": "text", "text": _TEXT}]
        if last_tool_pending:
            final_content.append({"type": "tool_use", "id": "x", "name": "Agent", "input": {}})
        else:
            final_content.append(_bash_no_bg())
        entries.append(_assistant_entry(final_content))
        transcript = _write_transcript(tmp_path, entries)

        if background_tasks is _BACKGROUND_TASKS_OMITTED:
            actual = is_pending_async_work(str(transcript), "", session_state=None)
        else:
            actual = is_pending_async_work(str(transcript), "", background_tasks=background_tasks, session_state=None)
        expected = last_tool_pending or payload_pending or (transcript_pending and not payload_authoritative)
        assert actual is expected

    @pytest.mark.parametrize(
        ("background_tasks", "expected_authoritative", "expected_source"),
        [
            pytest.param([{}, {"type": "subagent"}], False, "background_tasks+transcript", id="mixed"),
            pytest.param([{"type": "subagent"}], True, "background_tasks", id="all-valid"),
        ],
    )
    def test_debug_output_reports_payload_authority_and_sources(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        background_tasks: object,
        expected_authoritative: bool,
        expected_source: str,
    ) -> None:
        monkeypatch.setenv("AGENT_TOOLKIT_STOP_GATE_DEBUG", "1")
        transcript = _write_transcript(
            tmp_path,
            [
                _user_entry("hello"),
                _user_async_launched_entry("toolu_bg1"),
                _user_entry("続き"),
                _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
            ],
        )
        assert is_pending_async_work(str(transcript), "", background_tasks=background_tasks, session_state=None) is True
        captured = capsys.readouterr()
        assert f"payload_authoritative={expected_authoritative}" in captured.err
        assert f"source={expected_source}" in captured.err

    def test_background_tasks_cover_auto_restart_after_completed_transcript(self, tmp_path: pathlib.Path) -> None:
        transcript = _write_transcript(
            tmp_path,
            [
                _user_entry("hello"),
                _user_async_launched_entry("toolu_bg1"),
                _user_task_notification_entry("toolu_bg1"),
                _user_entry("続き"),
                _assistant_entry([{"type": "text", "text": _TEXT}]),
            ],
        )
        assert is_pending_async_work(str(transcript), "", session_state=None) is False
        assert (
            is_pending_async_work(
                str(transcript),
                "",
                background_tasks=[{"type": "subagent", "id": "agent-restarted", "status": "running"}],
                session_state=None,
            )
            is True
        )
        assert is_pending_async_work(str(transcript), "", background_tasks=[], session_state=None) is False

    def test_empty_background_tasks_do_not_hide_mcp_background_remainder(self, tmp_path: pathlib.Path) -> None:
        transcript = _write_transcript(
            tmp_path,
            [
                _assistant_entry([{"type": "tool_use", "id": "toolu_mcp", "name": "mcp__agents_server__wait", "input": {}}]),
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_mcp",
                                "content": _host_mcp_notice("task-1"),
                            }
                        ],
                    },
                },
                _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
            ],
        )

        assert is_pending_async_work(str(transcript), "", background_tasks=[], session_state=None) is True

    @pytest.mark.parametrize("phrase", _QUOTED_NOTICE_PHRASES)
    def test_mcp_result_quoting_notice_is_not_pending(self, tmp_path: pathlib.Path, phrase: str) -> None:
        quoted = f"background_tasks_test.py:1: {phrase.format(task_id='task-1')}"
        transcript = _write_transcript(
            tmp_path,
            [
                _assistant_entry([{"type": "tool_use", "id": "toolu_grep", "name": "mcp__search__grep", "input": {}}]),
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_grep",
                                "content": [{"type": "text", "text": quoted}],
                            }
                        ],
                    },
                },
                _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
            ],
        )

        assert is_pending_async_work(str(transcript), "", background_tasks=[], session_state=None) is False

    def test_empty_background_tasks_hide_agent_remainder(self, tmp_path: pathlib.Path) -> None:
        transcript = _write_transcript(
            tmp_path,
            [
                _user_async_launched_entry("toolu_bg1"),
                _assistant_entry([{"type": "text", "text": _TEXT}, _bash_no_bg()]),
            ],
        )

        assert is_pending_async_work(str(transcript), "", background_tasks=[], session_state=None) is False
