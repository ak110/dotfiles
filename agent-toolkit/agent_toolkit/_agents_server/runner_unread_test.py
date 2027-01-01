from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    claude,
    runner,
    runner_client,
    runner_manager,
    subagent_contract,
    unread_sends,
)
from agent_toolkit._agents_server.runner_test import _AGENT, _create
from agent_toolkit._agents_server.session_errors import ActionableTimeoutError
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._agents_server.state_resume import ResumePrompt
from agent_toolkit._common import (
    agents_db,
    agents_replacement,
    agents_replies,
    delivery_class,
    message_format,
    session_record_paths,
)
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    FakeBackend,
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
    _complete,
)
from agent_toolkit._testing.config_support import observe_stopping_subscriptions
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.delegation_flow_support import _wait
from agent_toolkit._testing.runner_support import Engine, Hold, Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _hold as _hold
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_DONE = "状態: completed\n結果: 完了"


def _line(kind: str, text: str) -> str:
    return json.dumps({"type": kind, "message": {"content": text}}, ensure_ascii=False) + "\n"


@pytest.fixture(name="record")
def _record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = tmp_path / "record.jsonl"
    path.write_text(_line("user", message_format.request_marker(1)) + _line("assistant", "着手"), encoding="utf-8")
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _id, **_options: (path,))
    return path


def _sends(agent_id: str) -> list[Any]:
    with agents_db.connect() as connection:
        return connection.execute("SELECT * FROM messages WHERE agent_id=? AND kind='send'", (agent_id,)).fetchall()


def _reports(agent_id: str, kind: str) -> list[dict[str, Any]]:
    with agents_db.connect() as connection:
        rows = connection.execute("SELECT body FROM messages WHERE agent_id=? AND kind=? ORDER BY id", (agent_id, kind))
        return [json.loads(row["body"]) for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [None, False, True], ids=["unread", "unanswered", "answered"])
async def test_send_left_at_the_end_of_the_turn_is_delivered_once(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    record: pathlib.Path,
    answered: bool | None,
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加の指示"))["delivery"] == "steered"
        (sent,) = _sends(agent_id)
        assert sent["consumed_at"] is None and agents_replies.sent_mark(sent) == "accepted"
        if answered is not None:
            with record.open("a", encoding="utf-8") as stream:
                stream.write(_line("user", message_format.request_marker(sent["id"])))
                if answered:
                    stream.write(_line("assistant", "了解"))
        place.release.set()
        await ended(agent_id)
    (sent,) = _sends(agent_id)
    assert sent["consumed_at"] is not None and agents_replies.sent_mark(sent) == "accepted"
    assert len(place.prompts) == (2 if answered else 3)
    if not answered:
        assert ("追加の指示" if answered is None else runner._CONTINUE) in place.prompts[-1]
    assert len(_reports(agent_id, "result")) == (1 if answered else 2) and _reports(agent_id, "notice") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_send_whose_turn_was_cut_by_a_slow_stop_is_continued(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    record: pathlib.Path,
    answered: bool,
) -> None:

    def write(message_id: int) -> None:
        with record.open("a", encoding="utf-8") as stream:
            stream.write(_line("user", message_format.request_marker(message_id)) + _line("assistant", "着手"))

    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加の指示"))["delivery"] == "steered"
        (sent,) = _sends(agent_id)
        if answered:
            write(sent["id"])
        cut = [] if answered else [sent["id"]]

        async def close(_self: Engine) -> None:
            while cut:
                write(cut.pop())
            raise TimeoutError("停止が期限を過ぎた")

        monkeypatch.setattr(Engine, "close", close)
        place.release.set()
        await ended(agent_id)
    assert len(place.prompts) == (2 if answered else 3)
    assert answered or runner._CONTINUE in place.prompts[-1]
    assert _sends(agent_id)[0]["consumed_at"] is not None and _reports(agent_id, "notice") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("crashed", [False, True])
@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.usefixtures("record")
async def test_unread_send_to_a_stopped_agent_is_reported(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, crashed: bool, stop: bool
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加の指示"))["delivery"] == "steered"
        if crashed:
            await _crash(place, agent_id)
        assert (await agent_operations.kill(agent_id, stop=stop))["status"] == "interrupted"
        await ended(agent_id)
    assert len(place.prompts) == 2
    (notice,) = _reports(agent_id, "notice")
    assert "追送は届いていない" in notice["body"] and "追加の指示" in notice["body"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("record")
async def test_crashed_agent_continues_with_the_unread_send(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加の指示"))["delivery"] == "steered"
        await _crash(place, agent_id)
        place.release.set()
        place.ensure()
        await until(lambda: len(place.prompts) == 3)
        await ended(agent_id)
    assert len(place.prompts) == 3
    assert runner._CONTINUE in place.prompts[-1] and place.prompts[-1].count("追加の指示") == 1
    (sent,) = _sends(agent_id)
    assert sent["consumed_at"] is not None and _reports(agent_id, "notice") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delivery", "mark", "text"),
    [("reply_failed", "not_delivered", "配送できなかった"), ("reply_ambiguous", "unconfirmed", "配送できたか確かめられない")],
)
@pytest.mark.usefixtures("record")
async def test_unread_send_lost_while_reopening_a_crashed_agent_is_reported(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    delivery: Any,
    mark: str,
    text: str,
) -> None:
    async def fail(self: Engine, session_id: str, prompt: ResumePrompt, *args: Any, **options: Any) -> SessionState:
        prompt.record_delivery(delivery)
        session = await FakeBackend.resume(self, session_id, Mock(deliver=AsyncMock()), *args, **options)
        session.status = "failed"
        session.error = {"requestNotSent": True} if delivery == "reply_failed" else {"message": "応答が途切れた"}
        session.record_turn_completed()
        session.touch()
        return session

    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加の指示"))["delivery"] == "steered"
        with agents_db.connect() as connection:
            connection.execute("UPDATE messages SET dedup_key='key' WHERE id=?", (_sends(agent_id)[0]["id"],))
        await _crash(place, agent_id)
        with monkeypatch.context() as patch:
            patch.setattr(Engine, "resume", fail)
            place.ensure()
            await until(lambda: _sends(agent_id)[0]["consumed_at"] is not None)
            await ended(agent_id)
        (sent,) = _sends(agent_id)
        assert agents_replies.sent_mark(sent) == mark
        (notice,) = _reports(agent_id, "notice")
        assert text in notice["body"] and "追加の指示" in notice["body"]
        with agents_db.connect() as connection:
            again = agents_db.post(connection, agent_id, "send", {"prompt": "追加の指示"}, dedup_key="key")
        assert (again != sent["id"]) is (mark == "not_delivered")
        place.release.set()
        place.ensure()
        await ended(agent_id)
    assert sum("追加の指示" in prompt for prompt in place.prompts) == (2 if mark == "not_delivered" else 1)


async def _crash(place: Place, agent_id: str) -> None:
    place.crashes = True
    await ended(agent_id)
    place.crashes = False


@pytest.mark.asyncio
@pytest.mark.parametrize(("since_boot", "warned"), [(-60.0, True), (60.0, False)], ids=["host-rebooted", "process-only"])
@pytest.mark.usefixtures("record")
async def test_only_an_agent_resumed_after_a_reboot_is_told_to_check_what_it_was_running(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    since_boot: float,
    warned: bool,
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await _crash(place, agent_id)
        with agents_db.connect() as connection:
            agents_db.update(connection, agent_id, engine_start=psutil.boot_time() + since_boot)
        place.release.set()
        place.ensure()
        await until(lambda: len(place.prompts) == 2)
        await ended(agent_id)
    assert runner._CONTINUE in place.prompts[-1]
    assert ("ホストが再起動した" in place.prompts[-1]) is warned


@pytest.mark.asyncio
@pytest.mark.parametrize("crashed", [False, True])
@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.usefixtures("record")
async def test_send_held_for_the_next_turn_runs_after_a_kill_unless_discarded(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, crashed: bool, stop: bool
) -> None:
    monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加の指示"))["delivery"] == "queued"
        assert len(place.prompts) == 1
        if crashed:
            await _crash(place, agent_id)
        assert (await agent_operations.kill(agent_id, stop=stop))["status"] == "interrupted"
        if not stop:
            await until(lambda: len(place.prompts) == 2)
        place.release.set()
        await ended(agent_id)
    assert sum("追加の指示" in prompt for prompt in place.prompts) == (0 if stop else 1)
    assert len(place.prompts) == (1 if stop else 2)
    assert len(_reports(agent_id, "notice")) == (1 if stop else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["finished", "interrupted"])
@pytest.mark.usefixtures("record")
async def test_sends_held_during_a_turn_reach_the_next_turn_together_in_order(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    changed: list[Any] = []

    async def record_followup(response: Any, changes: Any, _launch_prompt: str) -> None:
        changed.append((response["delivery"], changes))

    monkeypatch.setattr(subagent_contract, "record_followup", record_followup)
    monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        for prompt, changes in (("指示その1", None), ("指示その2", {"古い": "新しい"}), ("指示その3", None)):
            sent = await agent_operations.send_message(agent_id, prompt, contract_changes=changes)
            assert sent["delivery"] == "queued"
        if ending == "interrupted":
            await agent_operations.kill(agent_id)
        place.release.set()
        await until(lambda: len(place.prompts) == 2)
        await ended(agent_id)
    assert len(place.prompts) == 2
    delivered = place.prompts[1]
    positions = [delivered.index(f"指示その{number}") for number in (1, 2, 3)]
    assert positions == sorted(positions)
    assert all(message_format.request_marker(row["id"]) in delivered for row in _sends(agent_id))
    assert [json.loads(row["response"])["delivery"] for row in _sends(agent_id)] == ["reply_started", "steered", "steered"]
    assert changed == [("reply_started", {"古い": "新しい"})]
    assert [(report["status"], report["turn_seq"]) for report in _reports(agent_id, "result")] == [("completed", 2)]
    with agents_db.connect() as connection:
        assert agents_replacement.carried(connection, agent_id)["received"] == [row["id"] for row in _sends(agent_id)]
    assert _reports(agent_id, "notice") == []


def _steer(agent_id: str) -> list[str]:
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, agent_id)
        assert agent is not None
        given = agents_db.steer(connection, agent_id, agent["run_id"], agent["conv_id"])
    return [unread_sends.marked(row) for row in given]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("reached", ["answered", "recorded", "lost"])
async def test_sends_taken_during_a_turn_are_repeated_only_when_the_model_did_not_answer_them(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    record: pathlib.Path,
    reached: str,
    interrupted: bool,
) -> None:
    changed: list[Any] = []

    async def record_followup(response: Any, changes: Any, _launch_prompt: str) -> None:
        changed.append((response["delivery"], changes))

    monkeypatch.setattr(subagent_contract, "record_followup", record_followup)
    monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        for prompt, changes in (("変更", {"古い": "新しい"}), ("変更の取り消し", None)):
            await agent_operations.send_message(agent_id, prompt, contract_changes=changes)
        given = _steer(agent_id)
        assert ["取り消し" in prompt for prompt in given] == [False, True]
        with record.open("a", encoding="utf-8") as stream:
            if reached != "lost":
                stream.writelines(_line("user", prompt) for prompt in given)
            if reached == "answered":
                stream.write(_line("assistant", "続けます"))
        if interrupted:
            await agent_operations.kill(agent_id)
        place.release.set()
        await until(lambda: all(row["consumed_at"] is not None for row in _sends(agent_id)))
        await ended(agent_id)
    repeated = place.prompts[1:]
    assert len(repeated) == (0 if reached == "answered" else 1)
    assert all(prompt.index("変更\n") < prompt.index("変更の取り消し") for prompt in repeated)
    assert [changes for _, changes in changed] == [{"古い": "新しい"}]
    with agents_db.connect() as connection:
        resume = json.loads((agents_db.agent(connection, agent_id) or {})["resume"])
    assert json.dumps(resume, ensure_ascii=False).count('"変更の取り消し"') == 1
    assert _reports(agent_id, "notice") == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("record")
async def test_a_lost_send_does_not_resume_the_work_cut_by_a_kill_when_the_runner_dies_again(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = runner_manager.RunnerManager.send_message
    died: list[bool] = []

    async def die_once(self: Any, *args: Any, **options: Any) -> Any:
        if not died:
            died.append(True)
            place.crashes = True
            await asyncio.Event().wait()
        return await send(self, *args, **options)

    monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await agent_operations.send_message(agent_id, "別の方針で進める")
        assert len(_steer(agent_id)) == 1
        monkeypatch.setattr(runner_manager.RunnerManager, "send_message", die_once)
        await agent_operations.kill(agent_id)
        await until(lambda: bool(died))
        await _crash(place, agent_id)
        place.release.set()
        place.ensure()
        await until(lambda: all(row["consumed_at"] is not None for row in _sends(agent_id)))
        await ended(agent_id)
    assert "別の方針で進める" in place.prompts[-1]
    assert not any(runner._CONTINUE in prompt for prompt in place.prompts)


@pytest.mark.asyncio
@pytest.mark.usefixtures("record")
async def test_a_send_taken_just_as_it_starts_the_next_turn_is_not_lost(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    take, raced = agents_db.take, []

    def overtaken(connection: Any, message_id: int, run_id: str) -> bool:
        if agents_db.message(connection, message_id)["kind"] == "send" and not raced:
            raced.extend(_steer(agent_id))
        return take(connection, message_id, run_id)

    monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await agent_operations.send_message(agent_id, "追加の指示")
        monkeypatch.setattr(agents_db, "take", overtaken)
        place.release.set()
        await until(lambda: all(row["consumed_at"] is not None for row in _sends(agent_id)))
        await ended(agent_id)
    assert raced and sum("追加の指示" in prompt for prompt in place.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("record")
async def test_an_interrupt_while_recording_a_batched_send_does_not_drop_the_next_send(
    caller: pathlib.Path, place: Place, hold: Hold, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def record_followup(*_arguments: Any) -> None:
        await asyncio.to_thread(runner_client._post, agent_id, "interrupt", {})
        await until(hold.stopped)
        await asyncio.to_thread(runner_client._post, agent_id, "send", {"prompt": "後の指示"})

    monkeypatch.setattr(subagent_contract, "record_followup", record_followup)
    monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        for prompt, changes in (("指示その1", None), ("指示その2", {"古い": "新しい"})):
            await agent_operations.send_message(agent_id, prompt, contract_changes=changes)
        place.release.set()
        await until(lambda: len(_sends(agent_id)) == 3 and all(row["consumed_at"] is not None for row in _sends(agent_id)))
        await ended(agent_id)
    assert "後の指示" in place.prompts[-1] and len(place.prompts) == 3
    assert _reports(agent_id, "notice") == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("record")
async def test_a_held_send_for_a_successor_is_not_mixed_with_the_others(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude.ClaudeServerManager, "ACCEPTS_INPUT_WHILE_RUNNING", False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        for prompt, renews in (("続きの指示", False), ("別の仕事", True)):
            await agent_operations.send_message(agent_id, prompt, new_assignment=renews)
        place.release.set()
        await until(lambda: all(row["consumed_at"] is not None for row in _sends(agent_id)))
        await ended(agent_id)
    assert "続きの指示" in place.prompts[1] and not any("別の仕事" in prompt for prompt in place.prompts)
    assert json.loads(_sends(agent_id)[1]["response"])["delivery"] == "reply_handoff_required"


@pytest.mark.asyncio
@pytest.mark.usefixtures("record")
async def test_send_timed_out_while_reopening_is_sent_again(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resume = Engine.resume
    failures = [True]

    async def fail_once(*args: Any, **options: Any) -> Any:
        if failures:
            failures.pop()
            raise ActionableTimeoutError("時間切れ", next_action="待つ")
        return await resume(*args, **options)

    monkeypatch.setattr(Engine, "resume", fail_once)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        assert (await agent_operations.send_message(agent_id, "追加の指示"))["delivery"] == "reply_started"
        await ended(agent_id)
    assert failures == [] and len(place.prompts) == 2


@pytest.mark.asyncio
async def test_unread_send_survives_the_switch_of_the_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, record: pathlib.Path
) -> None:
    observe_stopping_subscriptions()
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=test-api-key\n")
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    clients: list[FakeClaudeClient] = []

    steered = asyncio.Event()

    class Client(FakeClaudeClient):
        def receive_messages(self) -> Any:
            messages = super().receive_messages()

            async def stream() -> Any:
                async for message in messages:
                    if self is clients[0] and isinstance(message, ResultMessage):
                        await steered.wait()
                    yield message

            return stream()

        async def query(self, prompt: str) -> None:
            await super().query(prompt)
            if self is not clients[0]:
                with record.open("a", encoding="utf-8") as stream:
                    stream.write(_line("user", prompt) + _line("assistant", _DONE))

    def factory(options: Any) -> FakeClaudeClient:
        first = [AssistantMessage("着手"), ResultMessage("Credit balance is too low", is_error=True)]
        messages = [SystemMessage(options.resume or "conversation"), *(first if not clients else _completed())]
        clients.append(Client([messages]))
        return clients[-1]

    def backend(self: runner_manager.RunnerManager, engine: str) -> Any:
        return self._backends.setdefault(
            engine,
            claude.ClaudeServerManager(self.sessions, self._condition, client_factory=factory),
        )

    accept = runner.Runner._accept

    def steered_before_the_failure(self: runner.Runner) -> None:
        if not self.unread and self.session is not None and len(clients) == 1:
            message_id = agents_db.post(self.connection, _AGENT, "send", {"prompt": "追加の指示"})
            assert message_id is not None
            agents_db.take(self.connection, message_id, self.run_id)
            agents_db.acknowledge(self.connection, message_id, {"delivery": "steered"})
            self.unread.add(message_id)
            steered.set()
            self.tasks[message_id] = asyncio.create_task(asyncio.sleep(0), name="send")
        accept(self)

    monkeypatch.setattr(runner.Runner, "_accept", steered_before_the_failure)
    monkeypatch.setattr(runner_manager.RunnerManager, "_backend", backend)
    _create(tmp_path)
    assert await asyncio.to_thread(runner.run, _AGENT) == 0
    assert len(clients) == 2 and sum(query.count("追加の指示") for query in clients[1].queries) == 1
    (sent,) = _sends(_AGENT)
    assert sent["consumed_at"] is not None and _reports(_AGENT, "notice") == []
    assert [report["status"] for report in _reports(_AGENT, "result")] == ["completed"]


def _completed() -> list[Any]:
    return [AssistantMessage("再開"), ResultMessage(_DONE)]


def test_unread_send_to_an_agent_that_kept_failing_can_be_sent_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, record: pathlib.Path
) -> None:
    del record
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: ["pid 1"])
    _create(tmp_path, state="active", conv_id="conversation", run_id="R1", fail_count=runner.MAX_FAILURES - 1)
    with agents_db.connect() as connection:
        agents_db.answer(connection, 1, {})
        message_id = agents_db.post(connection, _AGENT, "send", {"prompt": "追加の指示"})
        assert message_id is not None
        agents_db.take(connection, message_id, "R1")
        assert runner.run(_AGENT) == 1
        response = json.loads(agents_db.message(connection, message_id)["response"])
    assert response["error"]["delivery_class"] == delivery_class.RESENDABLE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "kept"),
    [
        ({"message": "Individual quota reached.", "usageLimit": {"resetsAt": "2099-01-01T00:00:00+00:00"}}, False),
        ({"message": "一時的な失敗"}, True),
        (None, True),
    ],
    ids=["usage-limit", "other-failure", "completed"],
)
async def test_queued_sends_do_not_reenter_a_conversation_stopped_by_the_usage_limit(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    error: dict[str, Any] | None,
    kept: bool,
    hold: Hold,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = Engine._run

    def fail_first(self: Engine, session: SessionState) -> None:
        if error is None or len(place.prompts) > 1:
            run(self, session)
            return

        async def work() -> None:
            while not place.release.is_set():
                await asyncio.sleep(0.01)
            session.observe_model_output()
            _complete(session, message="着手", error=error)

        self.pending.append(asyncio.create_task(work()))

    monkeypatch.setattr(Engine, "_run", fail_first)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller, "agy:gemini-4-neon/medium"))["session_id"]
        for text in ("追加1", "追加2"):
            assert (await agent_operations.send_message(agent_id, text))["delivery"] == "queued"
        hold.close()
        place.release.set()
        if kept:
            await until(hold.entered.is_set)
            with agents_db.connect() as connection:
                pending = agents_db.pending_reports(connection, [agent_id])
            hold.opened.set()
            assert not pending
        await ended(agent_id)
        notices = [report["body"] for report in _reports(agent_id, "notice")]
        if kept:
            assert len(place.prompts) == 2 and all(text in place.prompts[1] for text in ("追加1", "追加2"))
            assert notices == []
            assert [report["status"] for report in _reports(agent_id, "result")] == ["completed"]
            code, out = await asyncio.to_thread(_wait, capsys)
            assert code == 0 and out.count("依頼2件") == 1, out
            assert await runner_client.stop(agent_id) == {}
            return
        assert len(place.prompts) == 1
        assert [agents_replies.sent_mark(sent) for sent in _sends(agent_id)] == ["not_delivered"] * 2
        assert ["追加1" in notices[0], "追加2" in notices[1]] == [True, True] and len(notices) == 2
        assert all(f"--handoff-from {agent_id}" in notice for notice in notices)
        assert [report["status"] for report in _reports(agent_id, "result")] == ["failed"]
        hold.opened.set()
        await agent_operations.send_message(agent_id, "枠が戻った後の依頼")
        await ended(agent_id)
    assert len(place.prompts) == 2 and "枠が戻った後の依頼" in place.prompts[1]
