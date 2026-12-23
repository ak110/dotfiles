"""posttooluse_backgroundの契約テスト。"""

import json
import pathlib

import pytest

from agent_toolkit._agents_server.result_projection import FULL_REVIEW_RECEIPT_ACTIONS, RESULT_GUIDANCE_NAMES
from agent_toolkit._common import session_state
from agent_toolkit._common.output_policy import GUIDANCE_STATE, REVIEW_RECEIPT_STATE
from agent_toolkit._hooks import (
    background_task_outputs,
    posttooluse,
    stop,
    user_prompt_submit,
)
from agent_toolkit._hooks.pretooluse import dispatch
from agent_toolkit._testing.helpers import _read_state
from agent_toolkit._testing.posttooluse_support import (
    _run,
    _TestAgentsServerSessionStateSupport,
)


class TestAgentsServerSessionState(_TestAgentsServerSessionStateSupport):
    def test_background_kill_notice_clears_pending_observation(self, tmp_path: pathlib.Path) -> None:
        operation = "kill"
        sid = "background-kill"
        remote_session_id = "remote-background-kill"
        self._start_pending_session(tmp_path, sid, remote_session_id)
        result = _run(
            {
                "session_id": sid,
                "tool_name": f"mcp__plugin_agent-toolkit_agents_server__{operation}",
                "tool_input": {"session_id": remote_session_id},
                "tool_response": self._background_notice_response(operation),
            },
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        record = _read_state(tmp_path, sid)["agents_server_sessions"][remote_session_id]
        assert record["pending_observation"] is False

        assert record["status"] == "running"
        assert record["turn_id"] == "turn-1"

    @pytest.mark.parametrize("operation", ["start", "start_explore"])
    def test_background_notice_of_start_records_nothing(self, tmp_path: pathlib.Path, operation: str) -> None:
        sid = f"background-start-{operation}"
        result = _run(
            {
                "session_id": sid,
                "tool_name": f"mcp__plugin_agent-toolkit_agents_server__{operation}",
                "tool_input": {"cwd": str(tmp_path), "prompt": "委譲する"},
                "tool_response": self._background_notice_response(operation),
            },
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        assert not _read_state(tmp_path, sid).get("agents_server_sessions", {})

    def test_background_notice_of_send_message_keeps_state(self, tmp_path: pathlib.Path) -> None:
        sid = "background-send-message"
        remote_session_id = "remote-background-send-message"
        self._start_pending_session(tmp_path, sid, remote_session_id)
        result = _run(
            {
                "session_id": sid,
                "tool_name": "mcp__plugin_agent-toolkit_agents_server__send_message",
                "tool_input": {"session_id": remote_session_id, "prompt": "続行する"},
                "tool_response": self._background_notice_response("send_message"),
            },
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        record = _read_state(tmp_path, sid)["agents_server_sessions"][remote_session_id]
        assert record["pending_observation"] is True

    def test_background_notice_does_not_create_unknown_session(self, tmp_path: pathlib.Path) -> None:
        sid = "background-unknown-session"
        known_session_id = "remote-known"
        self._start_pending_session(tmp_path, sid, known_session_id)
        result = _run(
            {
                "session_id": sid,
                "tool_name": "mcp__plugin_agent-toolkit_agents_server__kill",
                "tool_input": {"session_id": "remote-unknown"},
                "tool_response": self._background_notice_response("kill"),
            },
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        sessions = _read_state(tmp_path, sid)["agents_server_sessions"]
        assert "remote-unknown" not in sessions
        assert sessions[known_session_id]["pending_observation"] is True


def _bash_launch(
    tmp_path: pathlib.Path, sid: str, command: str, *, tool_id: str = "toolu_background"
) -> tuple[dict, pathlib.Path]:
    output = tmp_path / "background.output"
    transcript_path = tmp_path / "transcript.jsonl"
    tool_input = {"command": command}
    response = {"backgroundTaskId": "background", "stdout": "", "stderr": ""}
    event = {
        "session_id": sid,
        "cwd": str(tmp_path),
        "transcript_path": str(transcript_path),
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": tool_id,
        "tool_input": tool_input,
        "tool_response": response,
    }
    lines = [
        {
            "type": "assistant",
            "sessionId": sid,
            "message": {"content": [{"type": "tool_use", "name": "Bash", "id": tool_id, "input": tool_input}]},
        },
        {
            "type": "user",
            "sessionId": sid,
            "cwd": str(tmp_path),
            "toolUseResult": response,
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "content": f"Command running in background. Output is being written to: {output}.",
                    }
                ]
            },
        },
    ]
    transcript_path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    assert posttooluse.main(json.dumps(event)) == 0
    return event, output


def _deliver_completion(
    event: dict,
    output: pathlib.Path,
    code: int | None,
    *,
    status: str | None = None,
    tool_id: str = "toolu_background",
    task_id: str = "background",
) -> tuple[dict, str]:
    if status is None:
        status = "completed" if code == 0 else "failed"
    summary = "" if code is None else f"<summary>Background command finished with exit code {code}</summary>"
    prompt = (
        f"<task-notification><task-id>{task_id}</task-id><tool-use-id>{tool_id}</tool-use-id>"
        f"<output-file>{output}</output-file><status>{status}</status>{summary}</task-notification>"
    )
    payload = {key: event[key] for key in ("session_id", "cwd", "transcript_path")}
    transcript_path = pathlib.Path(payload["transcript_path"])
    prompt_id = f"prompt-{len(transcript_path.read_bytes())}"
    payload["prompt_id"] = prompt_id
    assert user_prompt_submit.main(json.dumps({**payload, "prompt": prompt})) == 0
    with transcript_path.open("a", encoding="utf-8") as stream:
        delivered = {
            "type": "user",
            "sessionId": payload["session_id"],
            "promptId": prompt_id,
            "origin": {"kind": "task-notification"},
            "message": {"content": prompt},
        }
        print(json.dumps(delivered), file=stream)
    return payload, prompt


def _completion(event: dict, output: pathlib.Path, code: int | None) -> None:
    payload, _prompt = _deliver_completion(event, output, code, tool_id=event["tool_use_id"])
    posttooluse.record_delivered_bash_completion(payload)


@pytest.mark.parametrize(
    ("command", "code", "key"),
    (
        ("atk run-script wi-processing-list-create --", 0, "current_plan_file_path"),
        ("atk agents wait", 0, REVIEW_RECEIPT_STATE),
        ("pytest sample_test.py", 0, None),
    ),
)
def test_bash_result_is_recorded_at_matched_completion(
    tmp_path: pathlib.Path, command: str, code: int | None, key: str | None
) -> None:
    session = "background-evidence"
    event, output = _bash_launch(tmp_path, session, command)
    keys = {"current_plan_file_path", REVIEW_RECEIPT_STATE}
    assert not keys.intersection(session_state.read_state(session))
    plan = pathlib.Path.home() / ".claude" / "plans" / "29-0900_test.md"
    receipt = sorted(FULL_REVIEW_RECEIPT_ACTIONS)[0]
    output.write_text(
        f"{plan}\n終了行: session_id=review label=test status=completed next_action={receipt} "
        'read_requirements=["agent-basics:review-standards/SKILL.md"]\n',
        encoding="utf-8",
    )
    _completion(event, output, code)
    state = session_state.read_state(session)
    assert keys.intersection(state) == ({key} if key is not None else set())
    if key == "current_plan_file_path":
        assert state[key] == str(plan)
    elif key == REVIEW_RECEIPT_STATE:
        assert state[key]["main"]["required"] == ["agent-basics:review-standards/SKILL.md"]
        assert state[GUIDANCE_STATE]["main"] == [RESULT_GUIDANCE_NAMES[receipt]]


@pytest.mark.parametrize("tool_id", ["toolu_background", "repl_26ca82b1-0ac1-49a0-992e-513f9ae9fdc7"])
def test_session_exit_resets_process_wi_when_background_job_finishes(tmp_path: pathlib.Path, tool_id: str) -> None:
    session = "background-session-exit"
    session_state.update_state(session, lambda state: {**state, "process_wi_skill_invoked": True})
    event, output = _bash_launch(tmp_path, session, "atk agents-exit-session", tool_id=tool_id)
    assert session_state.read_state(session)["process_wi_skill_invoked"]
    output.write_text('{"exit_session_invoked": true}\n', encoding="utf-8")
    _completion(event, output, 0)
    assert not session_state.read_state(session)["process_wi_skill_invoked"]


@pytest.mark.parametrize("host_notification", (False, True))
def test_bash_completion_can_be_delivered_inside_the_current_turn(tmp_path: pathlib.Path, host_notification: bool) -> None:
    session = "background-during-turn"
    event, output = _bash_launch(tmp_path, session, "atk agents wait")
    receipt = sorted(FULL_REVIEW_RECEIPT_ACTIONS)[0]
    output.write_text(
        f"終了行: session_id=review label=test status=completed next_action={receipt} "
        'read_requirements=["agent-basics:review-standards/SKILL.md"]\n',
        encoding="utf-8",
    )
    prompt_id = "active-prompt"
    prompt = (
        "<task-notification><task-id>background</task-id><tool-use-id>toolu_background</tool-use-id>"
        f"<output-file>{output}</output-file><status>completed</status>"
        "<summary>Background command completed (exit code 0)</summary></task-notification>"
    )
    payload = {key: event[key] for key in ("session_id", "cwd", "transcript_path")} | {"prompt_id": prompt_id}
    with pathlib.Path(payload["transcript_path"]).open("a", encoding="utf-8") as stream:
        print(
            json.dumps(
                {"type": "user", "sessionId": session, "promptId": prompt_id, "message": {"content": "担当の終了を待つ"}}
            ),
            file=stream,
        )
    assert user_prompt_submit.main(json.dumps({**payload, "prompt": prompt})) == 0
    posttooluse.record_delivered_bash_completion(payload)
    assert REVIEW_RECEIPT_STATE not in session_state.read_state(session)
    with pathlib.Path(payload["transcript_path"]).open("a", encoding="utf-8") as stream:
        print(
            json.dumps(
                {
                    "type": "attachment",
                    "sessionId": session,
                    "attachment": {
                        "type": "queued_command",
                        "prompt": prompt,
                        "origin": {"kind": "task-notification" if host_notification else "user"},
                    },
                }
            ),
            file=stream,
        )
    posttooluse.record_delivered_bash_completion(payload)
    state = session_state.read_state(session)
    assert (REVIEW_RECEIPT_STATE in state) is host_notification
    posttooluse.record_delivered_bash_completion(payload)
    assert session_state.read_state(session) == state


def _trigger_pretooluse(payload: dict) -> None:
    assert dispatch.main(json.dumps({**payload, "hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}})) == 0


@pytest.mark.parametrize("kind", ("unreadable", "unmatched", "other_status", "unrelated"))
@pytest.mark.parametrize(
    ("command", "code"),
    (
        ("atk wi add --body-file example.md", 1),
        ("atk run-script wi-processing-list-create --", 0),
        ("atk agents-exit-session", 0),
        ("atk agents wait", 0),
    ),
)
def test_unusable_bash_completion_preserves_results_without_rescanning(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str, command: str, code: int
) -> None:
    session = "background-unusable-completion"
    session_state.update_state(session, lambda state: {**state, "process_wi_skill_invoked": True})
    event, output = _bash_launch(tmp_path, session, command)
    plan = pathlib.Path.home() / ".claude" / "plans" / "29-0900_test.md"
    receipt = sorted(FULL_REVIEW_RECEIPT_ACTIONS)[0]
    if kind != "unreadable":
        stdout = (
            '{"exit_session_invoked": true}'
            if command == "atk agents-exit-session"
            else f"{plan}\n終了行: session_id=review label=test status=completed next_action={receipt} "
            'read_requirements=["agent-basics:review-standards/SKILL.md"]\n'
        )
        output.write_text(stdout, encoding="utf-8")
    payload, prompt = _deliver_completion(
        event,
        output,
        code,
        status="stopped" if kind == "other_status" else None,
        tool_id="toolu_other" if kind == "unmatched" else "toolu_background",
        task_id="unrelated" if kind == "unrelated" else "background",
    )

    def observed() -> tuple:
        state = session_state.read_state(session)
        return (
            state.get("current_plan_file_path"),
            state.get("process_wi_skill_invoked"),
            state.get(REVIEW_RECEIPT_STATE),
        )

    before = observed()
    reads = 0
    original = background_task_outputs.transcript.read_transcript_entries

    def count_reads(path: str) -> list[dict]:
        nonlocal reads
        reads += 1
        return original(path)

    monkeypatch.setattr(background_task_outputs.transcript, "read_transcript_entries", count_reads)
    _trigger_pretooluse(payload)
    pending = session_state.read_state(session).get(background_task_outputs._PENDING_COMPLETION)
    assert pending == ({"background": None} if kind == "unrelated" else None)
    assert observed() == before
    assert user_prompt_submit.main(json.dumps({**payload, "prompt": prompt})) == 0
    _trigger_pretooluse(payload)
    stop.evaluate(json.dumps({**payload, "hook_event_name": "Stop", "stop_hook_active": False}))
    assert observed() == before
    assert reads == (0 if kind == "unrelated" else 1)


@pytest.mark.parametrize("entry", ("pretooluse", "stop"))
def test_repeated_notification_cannot_reapply_completed_exit(tmp_path: pathlib.Path, entry: str) -> None:
    session = "background-repeat-completion"
    session_state.update_state(session, lambda state: {**state, "process_wi_skill_invoked": True})
    event, output = _bash_launch(tmp_path, session, "atk agents-exit-session")
    output.write_text('{"exit_session_invoked": true}\n', encoding="utf-8")
    payload, prompt = _deliver_completion(event, output, 0)
    _trigger_pretooluse(payload)
    assert session_state.read_state(session)["process_wi_skill_invoked"] is False

    session_state.update_state(session, lambda state: {**state, "process_wi_skill_invoked": True})
    assert user_prompt_submit.main(json.dumps({**payload, "prompt": prompt})) == 0
    if entry == "pretooluse":
        _trigger_pretooluse(payload)
    else:
        stop.evaluate(json.dumps({**payload, "hook_event_name": "Stop", "stop_hook_active": False}))
    assert session_state.read_state(session)["process_wi_skill_invoked"] is True


@pytest.mark.parametrize("child_first", (False, True))
def test_background_completion_keeps_parent_attribution(tmp_path: pathlib.Path, child_first: bool) -> None:
    session = "background-completion-owner"
    event, output = _bash_launch(tmp_path, session, "atk agents wait")
    receipt = sorted(FULL_REVIEW_RECEIPT_ACTIONS)[0]
    output.write_text(
        f"終了行: session_id=review label=test status=completed next_action={receipt} "
        'read_requirements=["agent-basics:review-standards/SKILL.md"]\n',
        encoding="utf-8",
    )
    payload, _prompt = _deliver_completion(event, output, 0)
    child_payload = {**payload, "agent_id": "child"}
    key = REVIEW_RECEIPT_STATE
    if child_first:
        _trigger_pretooluse(child_payload)
        assert not session_state.read_state(session).get(key)
    _trigger_pretooluse(payload)
    state = session_state.read_state(session)[key]
    assert state.get("main") and "child" not in state
    if not child_first:
        _trigger_pretooluse(child_payload)
        assert session_state.read_state(session)[key] == state


def test_completion_record_failure_tells_reader_to_recover_only_the_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(_payload: dict) -> list[str]:
        raise OSError("記録の読み取りに失敗した")

    monkeypatch.setattr(dispatch, "record_delivered_bash_completion", fail)
    _trigger_pretooluse({"session_id": "background-record-failure", "cwd": str(tmp_path)})
    notice = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "元の操作の成否とは別" in notice
    assert "元の操作は再発行せず、記録だけを回復する" in notice
