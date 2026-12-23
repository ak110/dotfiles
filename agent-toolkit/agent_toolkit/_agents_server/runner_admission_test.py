"""マシン全体の同時稼働数の空きを待つ間の、runnerの担当への追送と中断。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import json
import pathlib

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
def _busy(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """1人だけ動かせるマシンで、ほかに動いている担当の数。  pyfltr: allow-comment"""
    working = [0]
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "試験"))
    monkeypatch.setattr(admission, "observe", lambda *_args, **_kwargs: admission.Observation(working[0], 0, 0))
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.01)
    return working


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
