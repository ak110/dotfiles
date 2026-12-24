"""同じIDの担当を、新しい依頼の新しい会話へ替えること（process-loopの交代）。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import typing
import uuid

import pytest

from agent_toolkit._agents_server import admission, runner, runner_client
from agent_toolkit._common import agents_db, agents_replacement, runtime_environment
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]
_SUCCESSOR = "後任の依頼"


async def _replace(manager: typing.Any, agent_id: str, cwd: pathlib.Path, request_id: str | None = None) -> typing.Any:
    """process-loopの受付の子と同じ形で頼む。  pyfltr: allow-comment"""
    caller = runtime_environment.current()
    assert caller is not None
    environment = {**caller.environment, agents_db.REPLACES_ENV: agent_id}
    with (
        runtime_environment.bind(runtime_environment.CallerContext(environment, cwd)),
        runner_client.REQUEST_ID.set(request_id or str(uuid.uuid4())),
        admission.REPLY_AWAITED.set(False),
    ):
        return await runner_client.start(manager, "explore", _SUCCESSOR, str(cwd), label=None, model_type=HAIKU)


def _rows(kind: str) -> list[sqlite3.Row]:
    with agents_db.connect() as connection:
        return connection.execute("SELECT * FROM messages WHERE kind=? ORDER BY id", (kind,)).fetchall()


def _state(agent_id: str) -> sqlite3.Row:
    with agents_db.connect() as connection:
        selected = agents_db.agent(connection, agent_id)
    assert selected is not None
    return selected


async def _delivered(place: Place, agent_id: str) -> None:
    """残りの伝言が渡り、担当の仕事がなくなるまで、常駐の代わりにrunnerを始める。  pyfltr: allow-comment"""

    def idle() -> bool:
        place.ensure()
        return all(row["consumed_at"] for row in _rows("send")) and _state(agent_id)["state"] == "done"

    await until(idle)
    await ended(agent_id)


async def _send(agent_id: str, text: str) -> None:
    await asyncio.to_thread(runner_client._post, agent_id, "send", {"prompt": text})


async def test_a_running_conversation_gives_way_and_its_messages_reach_the_successor_once(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller))["session_id"]
        await _send(agent_id, "前任が受け取った伝言")
        await until(lambda: all(row["consumed_at"] for row in _rows("send")))
        response = await _replace(manager, agent_id, caller)
        await _send(agent_id, "後任への伝言")
        place.release.set()
        await _delivered(place, agent_id)
    assert response["session_id"] == agent_id
    successor = next(prompt for prompt in place.prompts if _SUCCESSOR in prompt)
    assert "前任が受け取った伝言" in successor and "後任への伝言" not in successor
    assert sum("後任への伝言" in prompt for prompt in place.prompts) == 1
    assert _state(agent_id)["conv_id"] != "claude-session-1"
    with agents_db.connect() as connection:
        assert len(agents_db.conversations(connection, agent_id)) == 2
        assert agents_db.REPLACES_ENV not in json.loads(_state(agent_id)["caller"])["environment"]


async def test_an_ended_conversation_with_a_waiting_message_is_replaced_before_it_is_delivered(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller))["session_id"]
        await ended(agent_id)
        place.takes = False
        with agents_db.connect() as connection:
            agents_db.post(connection, agent_id, "send", {"prompt": "待っていた伝言"})
        await _replace(manager, agent_id, caller)
        place.takes = True
        await _delivered(place, agent_id)
    assert [(_SUCCESSOR in prompt, "待っていた伝言" in prompt) for prompt in place.prompts[1:]] == [
        (True, False),
        (False, True),
    ]


async def test_a_failed_replacement_returns_to_the_previous_conversation_with_its_messages(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller))["session_id"]
        place.start_error = RuntimeError("始められない")
        with pytest.raises(ActionableError, match="始められない"):
            await _replace(manager, agent_id, caller)
        place.start_error = None
        place.release.set()
        await _send(agent_id, "失敗の後の伝言")
        await _delivered(place, agent_id)
    assert _state(agent_id)["conv_id"] == "claude-session-1"
    assert _state(agent_id)["state"] == "done"
    assert "失敗の後の伝言" in place.prompts[-1]


async def test_a_withdrawn_replacement_neither_starts_nor_can_be_requested_again(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller))["session_id"]
        await ended(agent_id)
        before = _state(agent_id)["caller"]
        monkeypatch.setattr(runner_client, "_spawn_directly", lambda *_args: None)
        place.takes = False
        requested, lost = str(uuid.uuid4()), str(uuid.uuid4())
        waiting = asyncio.create_task(_replace(manager, agent_id, caller, requested))
        await until(lambda: _rows("replace"))
        with agents_db.connect() as connection:
            assert agents_db.settle_unstarted(connection, requested, {"message": "遅い"})
            assert not agents_db.settle_unstarted(connection, requested, {"message": "2回目"})
            assert agents_db.settle_unstarted(connection, lost, {"message": "受付がない"})
        with pytest.raises(ActionableError, match="遅い"):
            await waiting
        assert _state(agent_id)["caller"] == before
        for request_id in (requested, lost):
            with pytest.raises(ActionableError):
                await _replace(manager, agent_id, caller, request_id)
        assert len(_rows("replace")) == 1 and len(place.prompts) == 1


async def test_a_runner_without_support_and_a_stopping_agent_are_not_replaced(tmp_path: pathlib.Path) -> None:
    del tmp_path
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id="a2-old",
            owner_root="root",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            cwd="/",
            caller={},
            plugin_root="/",
            launch={},
            row={"turn_seq": 1},
        )
        assert not agents_replacement.replaceable(connection, "a2-old"), "起動の途中"
        agents_db.answer(connection, 1, {})
        agents_db.update(connection, "a2-old", state="active", conv_id="c", resume={})
        assert not agents_replacement.replaceable(connection, "a2-old"), "動作中の交代を知らない版"
        assert agents_db.begin_run(connection, "a2-old", f"{agents_db.FRESH_RUN}1") is not None
        assert agents_replacement.replaceable(connection, "a2-old")
        agents_db.post(connection, "a2-old", "interrupt", {})
        assert not agents_replacement.replaceable(connection, "a2-old")


async def test_a_conversation_that_crashed_before_the_replacement_is_not_resumed(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_explore(manager, caller))["session_id"]
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        assert _state(agent_id)["state"] == "active"
        place.release.set()
        await _replace(manager, agent_id, caller)
        await ended(agent_id)
    assert not any(runner._CONTINUE in prompt for prompt in place.prompts)
    assert [_SUCCESSOR in prompt for prompt in place.prompts[1:]] == [True]
