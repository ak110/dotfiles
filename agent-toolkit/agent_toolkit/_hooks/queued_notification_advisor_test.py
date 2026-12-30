import io
import json
import pathlib
import sys

import pytest

from agent_toolkit import hook
from agent_toolkit._common.session_state import read_state
from agent_toolkit._hooks import background_tasks as _background_tasks
from agent_toolkit._hooks import notice, stop
from agent_toolkit._hooks import queued_notification_advisor as subject
from agent_toolkit._hooks import transcript_scan as _transcript_scan
from agent_toolkit._testing.helpers import _write_transcript

_OUTPUT_FILE = "/tmp/claude-1000/tasks/b6n4gipz5.output"


def _notification(task_id: str | None = "b6n4gipz5", output_file: str | None = _OUTPUT_FILE) -> str:
    parts = ["<task-notification>"]
    if task_id is not None:
        parts.append(f"<task-id>{task_id}</task-id>")
    if output_file is not None:
        parts.append(f"<output-file>{output_file}</output-file>")
    parts.append("<status>completed</status>")
    parts.append("</task-notification>")
    return "\n".join(parts)


def _queue(operation: str, content: str | None = None) -> dict:
    entry: dict[str, object] = {"type": "queue-operation", "operation": operation}
    if content is not None:
        entry["content"] = content
    return entry


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    _transcript_scan._TRANSCRIPT_ENTRIES_CACHE.clear()


def _evaluate(
    transcript: pathlib.Path, *, session_id: str = "queued-session", stop_hook_active: bool = False
) -> tuple[str, str]:
    _transcript_scan._TRANSCRIPT_ENTRIES_CACHE.clear()
    payload = {"session_id": session_id, "transcript_path": str(transcript), "stop_hook_active": stop_hook_active}
    notice.begin_delivery()
    decision, text = subject.evaluate(json.dumps(payload))
    notice.record_delivery(text)
    return decision, text


def test_enqueued_notification_reports_task_id_and_output_file(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(tmp_path, [_queue("enqueue", _notification())])

    decision, body = _evaluate(transcript)

    assert decision == "notify"
    assert "b6n4gipz5" in body
    assert _OUTPUT_FILE in body
    assert "全量を読み" in body
    assert "出力先が未通知" in body


@pytest.mark.parametrize("stop_hook_active", [False, True])
def test_stop_hook_active_does_not_suppress(tmp_path: pathlib.Path, stop_hook_active: bool) -> None:
    transcript = _write_transcript(tmp_path, [_queue("enqueue", _notification())])

    assert _evaluate(transcript, stop_hook_active=stop_hook_active)[0] == "notify"


def test_delegated_session_is_notified(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    transcript = _write_transcript(tmp_path, [_queue("enqueue", _notification())])

    assert _evaluate(transcript)[0] == "notify"


@pytest.mark.parametrize("launch_kind", ["Agent", "Task"])
@pytest.mark.parametrize("with_tool_id", [False, True])
def test_agent_notification_uses_returned_message(tmp_path: pathlib.Path, launch_kind: str, with_tool_id: bool) -> None:
    tool_id = "toolu_agent1"
    notification = _notification()
    if with_tool_id:
        notification = notification.replace("</task-notification>", f"<tool-use-id>{tool_id}</tool-use-id></task-notification>")
    entries = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_id, "name": launch_kind}]}},
        {
            "type": "user",
            "toolUseResult": {"agentId": "b6n4gipz5"},
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "起動済み"}]},
        },
        _queue("enqueue", notification),
    ]
    transcript = _write_transcript(tmp_path, entries)
    decision, body = _evaluate(transcript)
    assert decision == "notify"
    assert "本文を結果として" in body and "再取得は不要" in body
    assert "b6n4gipz5" in body
    assert _OUTPUT_FILE not in body
    assert "そのパスを`Read`の`file_path`に指定して" not in body
    assert _evaluate(transcript) == ("approve", "")


def test_mixed_agent_and_bash_notifications_keep_distinct_guidance(tmp_path: pathlib.Path) -> None:
    agent = _notification("agent", "/tmp/agent-transcript.jsonl").replace(
        "</task-notification>", "<tool-use-id>toolu_agent</tool-use-id></task-notification>"
    )
    bash = _notification("bash", "/tmp/bash.output").replace(
        "</task-notification>", "<tool-use-id>toolu_bash</tool-use-id></task-notification>"
    )
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": "toolu_agent", "name": "Agent"},
                        {"type": "tool_use", "id": "toolu_bash", "name": "Bash"},
                    ]
                },
            },
            _queue("enqueue", agent),
            _queue("enqueue", bash),
        ],
    )
    decision, body = _evaluate(transcript)
    assert decision == "notify"
    assert "本文を結果として" in body and "再取得は不要" in body
    assert "全量を読み" in body
    assert "/tmp/agent-transcript.jsonl" not in body
    assert "/tmp/bash.output" in body
    assert _evaluate(transcript) == ("approve", "")


def test_new_notification_after_notified_one_is_reported_alone(tmp_path: pathlib.Path) -> None:
    first = _notification()
    second = _notification("bj8pfie1d", "/tmp/claude-1000/tasks/bj8pfie1d.output")
    transcript = _write_transcript(tmp_path, [_queue("enqueue", first)])
    assert _evaluate(transcript)[0] == "notify"

    transcript = _write_transcript(tmp_path, [_queue("enqueue", first), _queue("enqueue", second)])
    decision, body = _evaluate(transcript)

    assert decision == "notify"
    assert "bj8pfie1d" in body
    assert "b6n4gipz5" not in body


class _ClosedOnFlush(io.StringIO):
    def flush(self) -> None:
        raise BrokenPipeError("応答を送り出す時点で出力先が閉じた")


def _run_stop_entry(entry: str, payload: str) -> int:
    if entry == "module":
        return stop.main(payload)
    with (
        io.TextIOWrapper(io.BytesIO(payload.encode("utf-8")), encoding="utf-8") as stdin,
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr(sys, "stdin", stdin)
        return hook.main(["stop"])


@pytest.mark.parametrize("entry", ("module", "launcher"))
def test_failed_flush_leaves_notice_pending_for_the_next_stop(tmp_path, monkeypatch, capsys, caplog, entry: str) -> None:
    session = "1cd5480a-92b1-4c1f-8ac5-db1d9d8fa934"
    transcript = _write_transcript(tmp_path, [_queue("enqueue", _notification("retry-flush"))])
    payload = json.dumps({"session_id": session, "hook_event_name": "Stop", "transcript_path": str(transcript)})
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("queued_notification_advisor",))

    output = _ClosedOnFlush()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", output)
        if entry == "module":
            with pytest.raises(BrokenPipeError, match="出力先が閉じた"):
                _run_stop_entry(entry, payload)
        else:
            assert _run_stop_entry(entry, payload) == 1
    assert "retry-flush" in notice.output_text(json.loads(output.getvalue()))
    assert "queued_notification_notified_ids" not in read_state(session)
    observed = capsys.readouterr()
    assert not observed.out
    assert not observed.err
    assert ("出力先が閉じた" in caplog.text) is (entry == "launcher")

    assert _run_stop_entry(entry, payload) == 0
    assert "retry-flush" in notice.output_text(json.loads(capsys.readouterr().out))
    assert read_state(session)["queued_notification_notified_ids"]["delivered"]


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param([_queue("enqueue", _notification()), _queue("dequeue")], id="dequeue"),
        pytest.param([_queue("enqueue", _notification()), _queue("remove", _notification())], id="remove"),
        pytest.param([_queue("enqueue", _notification()), _queue("popAll", _notification())], id="popAll"),
        pytest.param([_queue("enqueue", _notification()), _queue("popOne", _notification())], id="popOne"),
        pytest.param([], id="empty"),
    ],
)
def test_delivered_notifications_are_silent(tmp_path: pathlib.Path, entries: list[dict]) -> None:
    transcript = _write_transcript(tmp_path, entries)

    assert _evaluate(transcript) == ("approve", "")


def test_notification_without_output_file_shows_task_id_only(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(tmp_path, [_queue("enqueue", _notification(output_file=None))])

    decision, body = _evaluate(transcript)

    assert decision == "notify"
    assert "- task-id: b6n4gipz5\n" in body + "\n"
    assert "出力ファイル: " not in body


@pytest.mark.parametrize("operation", ["popAll", "popOne"])
def test_pop_removes_only_matching_content_from_stop_and_advisor(tmp_path: pathlib.Path, operation: str) -> None:
    first = _notification()
    second = _notification("other", "/tmp/other.output")
    entries = [
        _queue("enqueue", first),
        _queue("enqueue", second),
        _queue("enqueue", first),
        _queue(operation, "登録されていない本文"),
        _queue(operation, first),
    ]
    assert _background_tasks.queued_task_notification_contents(entries) == [second, first]
    transcript = _write_transcript(tmp_path, entries)
    assert _background_tasks.is_pending_async_work(str(transcript), "queued-session", background_tasks=[], session_state=None)
    entries.extend([_queue(operation, first), _queue(operation, second)])
    transcript = _write_transcript(tmp_path, entries)
    assert _evaluate(transcript) == ("approve", "")
    assert not _background_tasks.is_pending_async_work(
        str(transcript), "queued-session", background_tasks=[], session_state=None
    )


def _delivered_user(content: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": content}}


def test_notification_stays_when_agent_message_is_dequeued_first(tmp_path: pathlib.Path) -> None:
    agent_message = "<agent-message>委譲先からの途中報告</agent-message>"
    entries = [
        _queue("enqueue", _notification()),
        _queue("enqueue", agent_message),
        _queue("dequeue"),
        _delivered_user(agent_message),
    ]
    assert _background_tasks.queued_task_notification_contents(entries) == [_notification()]
    transcript = _write_transcript(tmp_path, entries)

    decision, body = _evaluate(transcript)

    assert decision == "notify"
    assert "b6n4gipz5" in body


def _hand_back(task_id: str, kind: str) -> dict:
    text = f'<agent-message from="{task_id}">\n[Subagent hand-back] 最終報告\n</agent-message>'
    if kind == "attachment":
        return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text}}
    return _delivered_user("Another Claude session sent a message:\n" + text)


def _resumed(task_id: str, tool_id: str) -> list[dict]:
    return [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_id, "name": "SendMessage"}]}},
        {
            "type": "user",
            "toolUseResult": {"success": True, "resumedAgentId": task_id},
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "再開した"}]},
        },
    ]


@pytest.mark.parametrize("kind", ["user", "attachment"])
@pytest.mark.parametrize("notified_first", [True, False])
def test_handed_back_subagent_is_not_reported_as_undelivered(tmp_path: pathlib.Path, kind: str, notified_first: bool) -> None:
    pair = [_queue("enqueue", _notification("agent")), _hand_back("agent", kind)]
    transcript = _write_transcript(tmp_path, pair if notified_first else pair[::-1])
    assert _evaluate(transcript) == ("approve", "")

    bash = [*pair, _queue("enqueue", _notification())]
    decision, body = _evaluate(_write_transcript(tmp_path, bash))
    assert decision == "notify" and _OUTPUT_FILE in body and "task-id: agent" not in body


def test_resumed_subagent_is_reported_without_output_file(tmp_path: pathlib.Path) -> None:
    launch = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_agent", "name": "Agent"}]}},
        {
            "type": "user",
            "toolUseResult": {"agentId": "agent"},
            "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_agent", "content": "起動済み"}]},
        },
    ]
    notification = _notification("agent").replace(
        "</task-notification>", "<tool-use-id>toolu_send</tool-use-id></task-notification>"
    )
    entries = [*launch, _hand_back("agent", "user"), *_resumed("agent", "toolu_send"), _queue("enqueue", notification)]
    decision, body = _evaluate(_write_transcript(tmp_path, entries))
    assert decision == "notify"
    assert "本文を結果として" in body and _OUTPUT_FILE not in body


def test_missing_transcript_path_is_silent() -> None:
    assert subject.evaluate(json.dumps({"session_id": "queued-session"})) == ("approve", "")
