"""runnerで動く担当が、起動枠を待つ間と会話を開き直す間に、届くか止まることを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import functools
import json
import pathlib
import threading
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    admission,
    mcp_tools,
    runner,
)
from agent_toolkit._common import agents_db, delivery_class
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import runner_support
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import Legacy, Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_send_waits_for_a_seat_longer_than_its_timeout(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    """起動枠を待つ間は追送を打ち切らず、待つ間に止めた時だけ届けない。  pyfltr: allow-comment"""
    limit = 2.0
    send = runner.RunnerManager.send_message
    monkeypatch.setattr(runner.RunnerManager, "send_message", functools.partialmethod(send, timeout=limit))
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "試験"))
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.01)
    working = 0
    monkeypatch.setattr(admission, "observe", lambda *_args, **_kwargs: admission.Observation(working, 0, 0))
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller, Legacy()))["session_id"]
        await ended(agent_id)
        working = 1
        sending = asyncio.create_task(mcp_tools.send_message(agent_id, "続けて"))
        await until(lambda: list(admission.admission_directory(None).glob("*.json")))
        if stop:
            assert (await mcp_tools.kill(agent_id))["status"] == "completed"
            with pytest.raises(ActionableError, match="中断か破棄を頼まれたため"):
                await sending
        else:
            await asyncio.sleep(limit + 0.5)
            assert not sending.done(), "起動枠を待つ間に打ち切った"
            working = 0
            assert (await sending)["delivery"] == "reply_started"
        await ended(agent_id)
    assert len(place.prompts) == (1 if stop else 2)


def _seats(monkeypatch: pytest.MonkeyPatch, count: int | None) -> None:
    """稼働数は実際の状態から数え、上限だけを決める。  pyfltr: allow-comment"""
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(count, "試験"))
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.01)


def _tickets() -> int:
    return len(list(admission.admission_directory(None).glob("*.json")))


@pytest.mark.asyncio
async def test_sends_waiting_for_a_seat_do_not_take_seats(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """枠を待つ追送は稼働数に入らず、動いていた担当が終われば全部届く。  pyfltr: allow-comment"""
    _seats(monkeypatch, None)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        waiting = [(await start_explore(manager, caller, Legacy()))["session_id"] for _ in range(2)]
        for agent_id in waiting:
            await ended(agent_id)
        place.release.clear()
        working = (await start_explore(manager, caller, Legacy()))["session_id"]
        _seats(monkeypatch, 1)
        sends = [asyncio.create_task(mcp_tools.send_message(agent_id, "続けて")) for agent_id in waiting]
        await until(lambda: _tickets() == 2)
        assert admission.observe().working_sessions == (working,)
        place.release.set()
        assert [reply["delivery"] for reply in await asyncio.gather(*sends)] == ["reply_started"] * 2
        for agent_id in (working, *waiting):
            await ended(agent_id)


@pytest.mark.asyncio
async def test_agents_that_crashed_together_all_resume_within_the_limit(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, _message_id: True)
    _seats(monkeypatch, 2)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        crashed = [(await start_explore(manager, caller, Legacy()))["session_id"] for _ in range(2)]
        place.crashes = True
        for agent_id in crashed:
            await ended(agent_id)
        place.crashes = False
        before = len(place.prompts)
        place.ensure()
        await until(lambda: len(place.prompts) == before + 2)
        place.release.set()
        for agent_id in crashed:
            await ended(agent_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_crashed_agent_stopped_while_waiting_for_a_seat_is_not_resumed(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, _message_id: True)
    _seats(monkeypatch, None)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller, Legacy()))["session_id"]
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        _seats(monkeypatch, 0)
        before = len(place.prompts)
        place.ensure()
        await until(lambda: _tickets() == 1)
        assert (await mcp_tools.kill(agent_id, stop=stop))["status"] == "interrupted"
        await ended(agent_id)
        assert len(place.prompts) == before
        if not stop:
            _seats(monkeypatch, None)
            place.release.set()
            assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
            await ended(agent_id)
            assert len(place.prompts) == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("waiting", ["resume", "send"])
async def test_kill_of_a_crashed_agent_cancels_the_sends_before_it(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, waiting: str, stop: bool
) -> None:
    """落ちた担当を止めたら、先に頼んだ追送では動かさず、後に頼んだ追送だけを届ける。  pyfltr: allow-comment"""
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, message_id: message_id == 1)
    _seats(monkeypatch, None)
    sending: asyncio.Task[Any] | None = None
    if waiting == "send":
        place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller, Legacy()))["session_id"]
        if waiting == "send":
            await ended(agent_id)
            _seats(monkeypatch, 0)
            sending = asyncio.create_task(mcp_tools.send_message(agent_id, "先の追送"))
            await until(lambda: _tickets() == 1)
        place.takes = False
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        if waiting == "resume":
            _seats(monkeypatch, 0)
            place.takes = True
            place.ensure()
            await until(lambda: _tickets() == 1)
            sending = asyncio.create_task(mcp_tools.send_message(agent_id, "先の追送"))
            await until(lambda: _open_kinds(agent_id) == ["send"])
        assert sending is not None
        before = len(place.prompts)
        stopping = asyncio.create_task(mcp_tools.kill(agent_id, stop=stop))
        await until(lambda: "interrupt" in _open_kinds(agent_id) or stopping.done())
        _seats(monkeypatch, None if waiting == "send" else 0)
        place.takes = True
        place.ensure()
        answer = await stopping
        _seats(monkeypatch, None)
        place.release.set()
        assert answer["status"] == "interrupted"
        with pytest.raises(ActionableError, match="中断か破棄を頼まれたため") as refused:
            await sending
        assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
        await ended(agent_id)
        assert len(place.prompts) == before
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
        assert selected is not None and selected["state"] == ("closed" if stop else "done")
        if not stop:
            assert (await mcp_tools.send_message(agent_id, "後の追送"))["delivery"] == "reply_started"
            await ended(agent_id)
            assert len(place.prompts) == before + 1


@pytest.mark.asyncio
async def test_kill_of_a_crashed_agent_reports_a_queued_send_and_keeps_a_later_one(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受け付けたと答えた追送の取りやめは通知で届き、中断より後の追送は動く。  pyfltr: allow-comment"""
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, message_id: message_id == 1)
    _seats(monkeypatch, None)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller, Legacy()))["session_id"]
        await ended(agent_id)
        _seats(monkeypatch, 0)
        assert (await mcp_tools.send_message(agent_id, "先の追送", timeout=0.1))["delivery"] == "reply_queued"
        await until(lambda: _tickets() == 1)
        place.takes = False
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        before = len(place.prompts)
        stopping = asyncio.create_task(mcp_tools.kill(agent_id))
        await until(lambda: _open_kinds(agent_id) == ["send", "interrupt"])
        later = asyncio.create_task(mcp_tools.send_message(agent_id, "後の追送"))
        await until(lambda: _open_kinds(agent_id) == ["send", "interrupt", "send"])
        _seats(monkeypatch, None)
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
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """枠を得た追送が会話を開き終える前に中断しても、始まったturnを止める。  pyfltr: allow-comment"""
    reopening, opened = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    resume = runner_support.Engine.resume

    async def slow(*args: Any, **options: Any) -> Any:
        loop.call_soon_threadsafe(reopening.set)
        await asyncio.to_thread(opened.wait)
        return await resume(*args, **options)

    monkeypatch.setattr(runner_support.Engine, "resume", slow)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller, Legacy()))["session_id"]
        await ended(agent_id)
        place.release.clear()
        sending = asyncio.create_task(mcp_tools.send_message(agent_id, "続けて"))
        await reopening.wait()
        stopping = asyncio.create_task(mcp_tools.kill(agent_id))
        await until(lambda: _open_kinds(agent_id) == ["send", "interrupt"])
        await asyncio.sleep(
            runner.POLL_SECONDS * 3
        )  # 会話が開く前に、担当のプロセスが中断の依頼を読む。  # pyfltr: allow-comment
        opened.set()
        assert (await stopping)["status"] == "interrupted"
        await sending
        await ended(agent_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("seats", [0, 1])
async def test_kill_saved_before_the_process_starts_cancels_the_send(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, seats: int, stop: bool
) -> None:
    _seats(monkeypatch, None)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller, Legacy()))["session_id"]
        await ended(agent_id)
        place.release.clear()
        place.takes = False
        _seats(monkeypatch, seats)
        sending = asyncio.create_task(mcp_tools.send_message(agent_id, "続けて"))
        await until(lambda: _open_kinds(agent_id) == ["send"])
        stopping = asyncio.create_task(mcp_tools.kill(agent_id, stop=stop))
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
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller, Legacy()))["session_id"]
        await ended(agent_id)
        place.release.clear()
        place.takes = False
        stopping = asyncio.create_task(mcp_tools.kill(agent_id))
        await until(lambda: _open_kinds(agent_id) == ["interrupt"])
        sending = asyncio.create_task(mcp_tools.send_message(agent_id, "続けて"))
        await until(lambda: _open_kinds(agent_id) == ["interrupt", "send"])
        place.takes = True
        place.ensure()
        assert (await stopping)["status"] == "completed"
        assert (await sending)["delivery"] == "reply_started"
        place.release.set()
        await ended(agent_id)


@pytest.mark.asyncio
async def test_send_after_a_kill_during_the_start_is_delivered(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """起動の途中の中断は、次の追送を取り消さない。  pyfltr: allow-comment"""
    starting, opened = threading.Event(), threading.Event()
    start = runner_support.Engine.start

    async def slow(*args: Any, **options: Any) -> Any:
        starting.set()
        await asyncio.to_thread(opened.wait)
        return await start(*args, **options)

    monkeypatch.setattr(runner_support.Engine, "start", slow)
    _seats(monkeypatch, 5)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        launch = asyncio.create_task(start_explore(manager, caller, Legacy()))
        await until(starting.is_set)
        (row,) = agents_db.rows()
        agent_id = row["session_id"]
        stopping = asyncio.create_task(mcp_tools.kill(agent_id))
        await until(lambda: "interrupt" in _open_kinds(agent_id))
        await asyncio.sleep(
            runner.POLL_SECONDS * 3
        )  # 会話が開く前に、担当のプロセスが中断の依頼を読む。  # pyfltr: allow-comment
        sending = asyncio.create_task(mcp_tools.send_message(agent_id, "続けて"))
        await until(lambda: "send" in _open_kinds(agent_id))
        opened.set()
        await asyncio.gather(launch, stopping)
        assert (await sending)["delivery"] == "reply_started"
        place.release.set()
        await ended(agent_id)


def _open_kinds(agent_id: str) -> list[str]:
    with agents_db.connect() as connection:
        return [row["kind"] for row in agents_db.open_requests(connection, agent_id)]
