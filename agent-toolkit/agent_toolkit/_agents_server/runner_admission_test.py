"""マシン全体の同時稼働数の空きを待つ間の、runnerの担当への追送と中断。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import pathlib
from collections.abc import Generator
from typing import Any

import pytest

from agent_toolkit._agents_server import admission, mcp_tools, runner
from agent_toolkit._common import agents_db, delivery_class
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _REQUEST
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture(name="busy", autouse=True)
def _busy(monkeypatch: pytest.MonkeyPatch, place: Place) -> Generator[list[int]]:
    """1人だけ動かせるマシンで、試験の担当のほかに動いている担当の数。  pyfltr: allow-comment"""
    working = [0]
    observe = admission.observe

    def counted(*args: Any, **kwargs: Any) -> admission.Observation:
        observed = observe(*args, **kwargs)
        return dataclasses.replace(observed, working=observed.working + working[0])

    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "試験"))
    monkeypatch.setattr(admission, "observe", counted)
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.01)
    yield working
    # 失敗した試験が待たせた担当を進め、`place`の後始末を終わらせる。  # pyfltr: allow-comment
    del place
    monkeypatch.setattr(admission, "observe", lambda *_args, **_kwargs: admission.Observation(0, 0, 0))


async def _ended_agent(caller: pathlib.Path, place: Place) -> str:
    place.release.set()
    agent_id = (await mcp_tools.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
    await ended(agent_id)
    return agent_id


async def _waiting_send(agent_id: str) -> asyncio.Task[dict[str, object]]:
    sending = asyncio.create_task(mcp_tools.send_message(agent_id, "続けて"))
    await until(lambda: list(admission.admission_directory(None).glob("*.json")))
    return sending


@pytest.mark.asyncio
async def test_send_waits_for_a_slot_longer_than_the_delivery_limit(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, busy: list[int]
) -> None:
    monkeypatch.setattr(runner, "DELIVERY_SECONDS", 0.5)
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        busy[0] = 1
        sending = await _waiting_send(agent_id)
        await asyncio.sleep(1.0)
        busy[0] = 0
        assert (await sending)["delivery"] == "reply_started"
        await ended(agent_id)
    assert len(place.prompts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_kill_cancels_the_send_that_waits_for_a_slot(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    busy: list[int],
    stop: bool,
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        busy[0] = 1
        sending = await _waiting_send(agent_id)
        killed = asyncio.create_task(mcp_tools.kill(agent_id, stop=stop))
        try:
            answer = await asyncio.wait_for(asyncio.shield(killed), 5)
        finally:
            busy[0] = 0
        with pytest.raises(ActionableError) as refused:
            await sending
        await ended(agent_id)
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
    assert selected is not None and selected["state"] == ("closed" if stop else "done")
    assert answer["status"] == json.loads(selected["row"])["status"] == "completed"
    assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
    assert len(place.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2])
async def test_sends_waiting_for_a_slot_do_not_occupy_it(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    busy: list[int],
    count: int,
) -> None:
    """上限と同じ数の追送が空きを待っても、互いを待って止まらない。  pyfltr: allow-comment"""
    async with conversation(tmp_path, monkeypatch):
        agents = [await _ended_agent(caller, place) for _ in range(count)]
        monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(count, "試験"))
        busy[0] = count
        sending = [asyncio.create_task(mcp_tools.send_message(agent_id, "続けて")) for agent_id in agents]
        await until(lambda: len(list(admission.admission_directory(None).glob("*.json"))) == count)
        busy[0] = 0
        async with asyncio.timeout(5):
            answers = await asyncio.gather(*sending)
        for agent_id in agents:
            await ended(agent_id)
    assert [answer["delivery"] for answer in answers] == ["reply_started"] * count


@pytest.mark.asyncio
async def test_send_waits_while_another_agent_works(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        place.release.clear()
        other = (await mcp_tools.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        sending = await _waiting_send(agent_id)
        await asyncio.sleep(0.3)
        assert not sending.done() and len(place.prompts) == 2
        place.release.set()
        assert (await sending)["delivery"] == "reply_started"
        await ended(other)
        await ended(agent_id)


async def _crashed_agent(caller: pathlib.Path, place: Place, monkeypatch: pytest.MonkeyPatch) -> str:
    """動作中にrunnerが止まった担当を残す。  pyfltr: allow-comment"""
    monkeypatch.setattr(runner.Runner, "_recorded", lambda *_: True)
    agent_id = await _ended_agent(caller, place)
    with agents_db.connect() as connection:
        agents_db.update(connection, agent_id, state="active")
    return agent_id


@pytest.mark.asyncio
async def test_recovered_agent_does_not_occupy_the_slot_it_waits_for(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _crashed_agent(caller, place, monkeypatch)
        place.ensure()
        async with asyncio.timeout(5):
            await until(lambda: len(place.prompts) == 2)
        await ended(agent_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_kill_ends_the_recovered_agent_that_waits_for_a_slot(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    busy: list[int],
    stop: bool,
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _crashed_agent(caller, place, monkeypatch)
        busy[0] = 1
        place.ensure()
        await until(lambda: list(admission.admission_directory(None).glob("*.json")))
        async with asyncio.timeout(5):
            answer = await mcp_tools.kill(agent_id, stop=stop)
        await ended(agent_id)
        assert (answer["status"], answer["kill_requested"], len(place.prompts)) == ("interrupted", True, 1)
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
        assert selected is not None and selected["state"] == ("closed" if stop else "done")
        busy[0] = 0
        if not stop:
            assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
            await ended(agent_id)
            assert len(place.prompts) == 2
