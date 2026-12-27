from __future__ import annotations

import asyncio
import json
import pathlib
import threading
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    runner,
    state,
)
from agent_toolkit._common import agents_db, delivery_class
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import runner_support
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import Hold, Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _hold as _hold
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_start_stopped_before_its_conversation_opens_is_not_started(
    caller: pathlib.Path, place: Place, hold: Hold, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    hold.close()
    async with conversation(tmp_path, monkeypatch) as asker:
        launch = asyncio.create_task(start_explore(asker, caller))
        await until(hold.entered.is_set)
        (row,) = agents_db.rows()
        stopping = asyncio.create_task(agent_operations.kill(row["session_id"], stop=stop))
        await until(lambda: set(_open_kinds(row["session_id"])) & {"interrupt", "close"})
        await until(hold.stopped)
        hold.opened.set()
        assert (await stopping)["status"] == "interrupted"
        with pytest.raises(ActionableError, match="中断された"):
            await launch
    assert place.prompts == [] and agents_db.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_send_stopped_before_its_conversation_opens_is_not_delivered(
    caller: pathlib.Path, place: Place, hold: Hold, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        hold.close()
        sending = asyncio.create_task(agent_operations.send_message(agent_id, "続けて"))
        await until(hold.entered.is_set)
        stopping = asyncio.create_task(agent_operations.kill(agent_id, stop=stop))
        await until(lambda: "interrupt" in _open_kinds(agent_id))
        await until(hold.stopped)
        hold.opened.set()
        assert (await stopping)["status"] == "completed"
        with pytest.raises(ActionableError, match="中断か破棄を頼まれたため"):
            await sending
        await ended(agent_id)
    assert len(place.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("taken", [False, True])
async def test_kill_of_a_crashed_agent_cancels_the_sends_before_it(
    caller: pathlib.Path,
    place: Place,
    hold: Hold,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    taken: bool,
    stop: bool,
) -> None:
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, message_id: message_id == 1)
    sending: asyncio.Task[Any] | None = None
    if taken:
        place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        if taken:
            await ended(agent_id)
            hold.close()
            sending = asyncio.create_task(agent_operations.send_message(agent_id, "先の追送"))
            await until(hold.entered.is_set)
        place.takes = False
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        if not taken:
            sending = asyncio.create_task(agent_operations.send_message(agent_id, "先の追送"))
            await until(lambda: _open_kinds(agent_id) == ["send"])
        assert sending is not None
        before = len(place.prompts)
        stopping = asyncio.create_task(agent_operations.kill(agent_id, stop=stop))
        await until(lambda: "interrupt" in _open_kinds(agent_id))
        hold.opened.set()
        place.takes = True
        place.ensure()
        place.release.set()
        assert (await stopping)["status"] == "interrupted"
        with pytest.raises(ActionableError, match="中断か破棄を頼まれたため") as refused:
            await sending
        assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
        await ended(agent_id)
        assert len(place.prompts) == before
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
        assert selected is not None and selected["state"] == ("closed" if stop else "done")
        if not stop:
            assert (await agent_operations.send_message(agent_id, "後の追送"))["delivery"] == "reply_started"
            await ended(agent_id)
            assert len(place.prompts) == before + 1


@pytest.mark.asyncio
async def test_kill_of_a_crashed_agent_reports_a_queued_send_and_keeps_a_later_one(
    caller: pathlib.Path, place: Place, hold: Hold, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, message_id: message_id == 1)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        hold.close()
        assert (await agent_operations.send_message(agent_id, "先の追送", timeout=0.1))["delivery"] == "reply_queued"
        await until(hold.entered.is_set)
        place.takes = False
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        before = len(place.prompts)
        stopping = asyncio.create_task(agent_operations.kill(agent_id))
        await until(lambda: _open_kinds(agent_id) == ["send", "interrupt"])
        later = asyncio.create_task(agent_operations.send_message(agent_id, "後の追送"))
        await until(lambda: _open_kinds(agent_id) == ["send", "interrupt", "send"])
        hold.opened.set()
        place.takes = True
        place.ensure()
        assert (await stopping)["status"] == "interrupted"
        assert (await later)["delivery"] == "reply_started"
        await ended(agent_id)
        assert len(place.prompts) == before + 1 and "後の追送" in place.prompts[-1]
        with agents_db.connect() as connection:
            notices = [
                json.loads(row["body"])["body"]
                for row in connection.execute("SELECT body FROM messages WHERE agent_id=? AND kind='notice'", (agent_id,))
            ]
    assert len(notices) == 1 and "中断か破棄を頼まれたため" in notices[0] and "先の追送" in notices[0]


@pytest.mark.asyncio
async def test_kill_stops_a_send_that_is_reopening_the_conversation(
    caller: pathlib.Path, place: Place, hold: Hold, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reopening, opened = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    resume = runner_support.Engine.resume

    async def slow(*args: Any, **options: Any) -> Any:
        loop.call_soon_threadsafe(reopening.set)
        await asyncio.to_thread(opened.wait)
        return await resume(*args, **options)

    monkeypatch.setattr(runner_support.Engine, "resume", slow)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        place.release.clear()
        sending = asyncio.create_task(agent_operations.send_message(agent_id, "続けて"))
        await reopening.wait()
        stopping = asyncio.create_task(agent_operations.kill(agent_id))
        await until(lambda: _open_kinds(agent_id) == ["send", "interrupt"])
        await until(hold.stopped)
        opened.set()
        assert (await stopping)["status"] == "interrupted"
        await sending
        await ended(agent_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_kill_saved_before_the_process_starts_cancels_the_send(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        place.release.clear()
        place.takes = False
        sending = asyncio.create_task(agent_operations.send_message(agent_id, "続けて"))
        await until(lambda: _open_kinds(agent_id) == ["send"])
        stopping = asyncio.create_task(agent_operations.kill(agent_id, stop=stop))
        await until(lambda: _open_kinds(agent_id) == ["send", "interrupt"])
        place.takes = True
        place.ensure()
        answer = await stopping
        with pytest.raises(ActionableError, match="中断か破棄を頼まれたため") as refused:
            await sending
        assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
        await ended(agent_id)
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
    assert selected is not None and selected["state"] == ("closed" if stop else "done")
    assert answer["status"] == json.loads(selected["row"])["status"] == "completed"
    assert len(place.prompts) == 1


@pytest.mark.asyncio
async def test_kill_of_an_ended_agent_is_answered_before_the_next_turn_ends(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        place.release.clear()
        place.takes = False
        stopping = asyncio.create_task(agent_operations.kill(agent_id))
        await until(lambda: _open_kinds(agent_id) == ["interrupt"])
        sending = asyncio.create_task(agent_operations.send_message(agent_id, "続けて"))
        await until(lambda: _open_kinds(agent_id) == ["interrupt", "send"])
        place.takes = True
        place.ensure()
        assert (await stopping)["status"] == "completed"
        assert (await sending)["delivery"] == "reply_started"
        place.release.set()
        await ended(agent_id)


@pytest.mark.asyncio
async def test_send_after_a_kill_during_the_start_is_delivered(
    caller: pathlib.Path, place: Place, hold: Hold, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    starting, opened = threading.Event(), threading.Event()
    start = runner_support.Engine.start

    async def slow(*args: Any, **options: Any) -> Any:
        starting.set()
        await asyncio.to_thread(opened.wait)
        return await start(*args, **options)

    monkeypatch.setattr(runner_support.Engine, "start", slow)
    async with conversation(tmp_path, monkeypatch) as asker:
        launch = asyncio.create_task(start_explore(asker, caller))
        await until(starting.is_set)
        (row,) = agents_db.rows()
        agent_id = row["session_id"]
        stopping = asyncio.create_task(agent_operations.kill(agent_id))
        await until(lambda: "interrupt" in _open_kinds(agent_id))
        await until(hold.stopped)
        sending = asyncio.create_task(agent_operations.send_message(agent_id, "続けて"))
        await until(lambda: "send" in _open_kinds(agent_id))
        opened.set()
        await asyncio.gather(launch, stopping)
        assert (await sending)["delivery"] == "reply_started"
        place.release.set()
        await ended(agent_id)


@pytest.mark.asyncio
async def test_send_after_a_kill_during_the_switch_is_delivered(
    caller: pathlib.Path, place: Place, hold: Hold, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    switching, opened = threading.Event(), threading.Event()

    async def slow(_manager: Any, session: Any) -> None:
        session.unstarted_switch_attempted = True
        switching.set()
        await asyncio.to_thread(opened.wait)

    monkeypatch.setattr(runner.unstarted_switch, "applies", lambda session: not session.unstarted_switch_attempted)
    monkeypatch.setattr(runner.unstarted_switch, "switch", slow)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await until(switching.is_set)
        stopping = asyncio.create_task(agent_operations.kill(agent_id))
        await until(lambda: "interrupt" in _open_kinds(agent_id))
        await until(hold.stopped)
        sending = asyncio.create_task(agent_operations.send_message(agent_id, "続けて"))
        await until(lambda: "send" in _open_kinds(agent_id))
        opened.set()
        assert (await stopping)["status"] == "interrupted"
        assert (await sending)["delivery"] == "reply_started"
        place.release.set()
        await ended(agent_id)


def _open_kinds(agent_id: str) -> list[str]:
    with agents_db.connect() as connection:
        return [row["kind"] for row in agents_db.open_requests(connection, agent_id)]


@pytest.mark.asyncio
async def test_a_result_that_ended_before_the_killed_turn_is_kept(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opening = threading.Event()

    async def ends_first(self: runner_support.Engine, session: state.SessionState, prompt: str) -> dict[str, Any]:
        async with session.turn_control_lock:
            _complete(session, message="先の結果")
            opening.set()
            while not session.turn_control_lock._waiters:
                await asyncio.sleep(0.001)
            return await FakeBackend.send_message(self, session, prompt)

    monkeypatch.setattr(runner_support.Engine, "send_message", ends_first)
    monkeypatch.setattr(FakeBackend, "delivery", "reply_started", raising=False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await until(lambda: len(place.prompts) == 1)
        sending = asyncio.create_task(agent_operations.send_message(agent_id, "続けて"))
        await until(opening.is_set)
        assert (await agent_operations.kill(agent_id))["status"] == "interrupted"
        await sending
        await ended(agent_id)
    with agents_db.connect() as connection:
        rows = connection.execute("SELECT body FROM messages WHERE kind='result'").fetchall()
    assert [json.loads(row["body"])["agent_message"] for row in rows] == ["先の結果"]
