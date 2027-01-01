from __future__ import annotations

import json
import pathlib
import sqlite3
from typing import Any

import pytest

from agent_toolkit._agents_server.runner_test import _AGENT, _create
from agent_toolkit._common import agents_db, message_format, session_record_paths
from agent_toolkit._hooks import antigravity, runner_followups

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_RUN = f"{agents_db.STEERED_RUN}1"
_CONVERSATION = "agy-test-conversation"


@pytest.fixture(name="record", autouse=True)
def _record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = tmp_path / "transcript.jsonl"
    path.touch()
    monkeypatch.setattr(session_record_paths, "antigravity_record", lambda _id: path)
    monkeypatch.setenv(agents_db.AGENT_ENV, _AGENT)
    monkeypatch.setenv(agents_db.RUN_ENV, _RUN)
    _create(tmp_path, state="active", run_id=_RUN, conv_id=_CONVERSATION)
    with agents_db.connect() as connection:
        connection.execute("UPDATE messages SET consumed_at=created_at")
    return path


def _post(kind: agents_db.Kind, **body: Any) -> int:
    with agents_db.connect() as connection:
        message_id = agents_db.post(connection, _AGENT, kind, body)
    assert message_id is not None
    return message_id


def _taken(text: str) -> bool:
    return any(text in prompt for prompt in runner_followups.take(_CONVERSATION))


def test_held_sends_are_injected_in_order_before_the_next_model_call(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(antigravity.session_activity, "record_activity", lambda *_args, **_kwargs: None)
    numbers = [_post("send", prompt="次のWIへの着手を待つ"), _post("send", prompt="待たずに着手してよい")]
    payload = {
        "conversationId": _CONVERSATION,
        "workspacePaths": [str(tmp_path)],
        "transcriptPath": str(tmp_path / "transcript.jsonl"),
    }
    assert antigravity.main(json.dumps(payload), event="PostInvocation") == 0
    assert "userMessage" not in capsys.readouterr().out
    assert antigravity.main(json.dumps(payload), event="PreInvocation") == 0
    steps = json.loads(capsys.readouterr().out)["injectSteps"]
    prompts = [step["userMessage"] for step in steps if "userMessage" in step]
    assert ["待たずに" in prompt for prompt in prompts] == [False, True]
    assert all(message_format.request_marker(number) in prompt for number, prompt in zip(numbers, prompts, strict=True))
    assert all(map(message_format.has_request_marker, prompts))
    assert runner_followups.take(_CONVERSATION) == []


def test_a_later_send_waits_while_an_earlier_one_may_be_lost(record: pathlib.Path) -> None:
    first = _post("send", prompt="変更")
    assert _taken("変更")
    _post("send", prompt="取り消し")
    assert not _taken("取り消し")
    record.write_text(
        json.dumps({"type": "USER_INPUT", "content": message_format.request_marker(first)}) + "\n", encoding="utf-8"
    )
    assert _taken("取り消し")


@pytest.mark.parametrize("kind", ["interrupt", "close", "replace"])
def test_sends_stay_for_the_next_turn_when_the_turn_is_to_be_stopped(kind: agents_db.Kind) -> None:
    _post("send", prompt="指示")
    _post(kind)
    assert not _taken("指示")


def test_only_sends_before_a_different_request_are_taken() -> None:
    for body in ({"prompt": "前"}, {"prompt": "別の仕事", "new_assignment": True}, {"prompt": "後"}):
        _post("send", **body)
    (taken,) = runner_followups.take(_CONVERSATION)
    assert "前" in taken


@pytest.mark.parametrize(
    "case", ["subagent", "older-runner", "ended-run", "ended-turn", "delivering", "no-agent", "no-database", "busy"]
)
def test_sends_are_left_to_the_runner_when_the_turn_cannot_be_confirmed(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    earlier = _post("send", prompt="先の指示")
    _post("send", prompt="指示")
    with agents_db.connect() as connection:
        if case == "ended-turn":
            agents_db.update(connection, _AGENT, state="done")
        if case == "delivering":
            agents_db.take(connection, earlier, _RUN)
    if case == "older-runner":
        monkeypatch.setenv(agents_db.RUN_ENV, f"{agents_db.FRESH_RUN}1")
    if case == "ended-run":
        monkeypatch.setenv(agents_db.RUN_ENV, f"{agents_db.STEERED_RUN}2")
    if case == "no-agent":
        monkeypatch.delenv(agents_db.AGENT_ENV)
    if case == "no-database":
        monkeypatch.setenv("AGENT_TOOLKIT_STATE_HOME", "/nonexistent")
        monkeypatch.setattr(agents_db, "connect", lambda **_options: sqlite3.connect("file:/nonexistent?mode=rw", uri=True))
    if case == "busy":
        monkeypatch.setattr(runner_followups, "_WAIT_SECONDS", 0)
        with agents_db.connect() as holder, agents_db.transaction(holder):
            assert runner_followups.take(_CONVERSATION) == []
        return
    assert runner_followups.take("subagent-conversation" if case == "subagent" else _CONVERSATION) == []


def test_a_late_timeout_of_the_sender_keeps_the_taken_mark() -> None:
    message_id = _post("send", prompt="指示")
    assert _taken("指示")
    with agents_db.connect() as connection:
        assert not agents_db.acknowledge(connection, message_id, {"delivery": "reply_queued"})
        assert [row["id"] for row in agents_db.steered(connection, _AGENT, _RUN)] == [message_id]
