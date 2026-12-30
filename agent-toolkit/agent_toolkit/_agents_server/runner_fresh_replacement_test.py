from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import typing
import uuid
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import agent_operations, runner, runner_answers, runner_client, runner_manager
from agent_toolkit._common import agents_db, agents_replacement, agents_replies, runtime_environment
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")
_SUCCESSOR = "後任の依頼"


async def _replace(manager: typing.Any, agent_id: str, cwd: pathlib.Path, request_id: str | None = None) -> typing.Any:
    caller = runtime_environment.current()
    assert caller is not None
    environment = {**caller.environment, agents_db.REPLACES_ENV: agent_id}
    with (
        runtime_environment.bind(runtime_environment.CallerContext(environment, cwd)),
        runner_client.REQUEST_ID.set(request_id or str(uuid.uuid4())),
        runner_client.REPLY_AWAITED.set(False),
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


_PLACE = ("owner_root", "owner_writer", "launcher", "parent_id", "plugin_root", "cwd", "caller")


def _place_of(agent_id: str) -> dict[str, typing.Any]:
    return {name: _state(agent_id)[name] for name in _PLACE}


@pytest.fixture(name="other_requester")
def _other_requester(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """交代だけを別の会話と別のバージョンから頼んだことにする。 pyfltr: allow-comment(判断の理由)"""
    changed = {"owner_root": "other", "owner_writer": "other.json", "launcher": "other"}
    request = agents_replacement.request_replacement

    def requested(*args: typing.Any, **values: typing.Any) -> int | None:
        values.update(changed)
        return request(*args, **values)

    monkeypatch.setattr(agents_replacement, "request_replacement", requested)
    return changed


async def _delivered(place: Place, agent_id: str) -> None:

    def idle() -> bool:
        place.ensure()
        return all(row["consumed_at"] for row in _rows("send")) and _state(agent_id)["state"] == "done"

    await until(idle)
    await ended(agent_id)


async def _send(agent_id: str, text: str) -> None:
    await asyncio.to_thread(runner_client._post, agent_id, "send", {"prompt": text})


@pytest.mark.asyncio
async def test_a_running_conversation_gives_way_and_its_messages_reach_the_successor_once(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await _send(agent_id, "前任が受け取った伝言")
        await until(lambda: all(row["response"] for row in _rows("send")))
        response = await _replace(asker, agent_id, caller)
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


@pytest.mark.asyncio
async def test_an_ended_conversation_with_a_waiting_message_is_replaced_before_it_is_delivered(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        place.takes = False
        with agents_db.connect() as connection:
            agents_db.post(connection, agent_id, "send", {"prompt": "待っていた伝言"})
        await _replace(asker, agent_id, caller)
        place.takes = True
        await _delivered(place, agent_id)
    assert [(_SUCCESSOR in prompt, "待っていた伝言" in prompt) for prompt in place.prompts[1:]] == [
        (True, False),
        (False, True),
    ]


@pytest.mark.asyncio
async def test_a_failed_replacement_returns_to_the_previous_conversation_with_its_messages(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    other_requester: dict[str, str],
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        before = _place_of(agent_id)
        place.start_error = RuntimeError("始められない")
        with pytest.raises(ActionableError, match="始められない"):
            await _replace(asker, agent_id, caller)
        assert _place_of(agent_id) == before
        assert len(agents_db.awaited_agents("other", "other.json", "other", parent=None)) == 1, other_requester
        place.start_error = None
        place.release.set()
        await _send(agent_id, "失敗の後の伝言")
        await _delivered(place, agent_id)
    assert _state(agent_id)["conv_id"] == "claude-session-1"
    assert _state(agent_id)["state"] == "done"
    assert "失敗の後の伝言" in place.prompts[-1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_requester")
async def test_a_withdrawn_replacement_neither_starts_nor_can_be_requested_again(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        before = _place_of(agent_id)
        monkeypatch.setattr(runner_client, "_spawn_directly", lambda *_args: None)
        place.takes = False
        requested, lost = str(uuid.uuid4()), str(uuid.uuid4())
        waiting = asyncio.create_task(_replace(asker, agent_id, caller, requested))
        await until(lambda: _rows("replace"))
        with agents_db.connect() as connection:
            assert agents_db.settle_unstarted(connection, requested, {"message": "遅い"})
            assert not agents_db.settle_unstarted(connection, requested, {"message": "2回目"})
            assert agents_db.settle_unstarted(connection, lost, {"message": "受付がない"})
        with pytest.raises(ActionableError, match="遅い"):
            await waiting
        assert _place_of(agent_id) == before
        for request_id in (requested, lost):
            with pytest.raises(ActionableError):
                await _replace(asker, agent_id, caller, request_id)
        assert len(_rows("replace")) == 1 and len(place.prompts) == 1


@pytest.mark.asyncio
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
        assert not agents_replacement.replaceable(connection, "a2-old"), "動作中の交代を知らないバージョン"
        assert agents_db.begin_run(connection, "a2-old", f"{agents_db.FRESH_RUN}1") is not None
        assert agents_replacement.replaceable(connection, "a2-old")
        agents_db.post(connection, "a2-old", "interrupt", {})
        assert not agents_replacement.replaceable(connection, "a2-old")


@pytest.mark.asyncio
async def test_a_conversation_that_crashed_before_the_replacement_is_not_resumed(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        assert _state(agent_id)["state"] == "active"
        place.release.set()
        await _replace(asker, agent_id, caller)
        await ended(agent_id)
    assert not any(runner._CONTINUE in prompt for prompt in place.prompts)
    assert [_SUCCESSOR in prompt for prompt in place.prompts[1:]] == [True]


@pytest.mark.asyncio
async def test_a_replacement_cannot_be_withdrawn_once_the_predecessor_is_being_stopped(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    withdrawn: list[bool] = []
    requested = str(uuid.uuid4())
    kill = runner_manager.RunnerManager.kill

    async def stopping(self: runner_manager.RunnerManager, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        response = await kill(self, *args, **kwargs)
        with agents_db.connect() as connection:
            withdrawn.append(agents_db.settle_unstarted(connection, requested, {"message": "前任が再開した"}))
        return response

    monkeypatch.setattr(runner_manager.RunnerManager, "kill", stopping)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await _replace(asker, agent_id, caller, requested)
        place.release.set()
        await _delivered(place, agent_id)
    assert withdrawn == [False]
    assert _SUCCESSOR in place.prompts[-1]


@pytest.mark.asyncio
async def test_a_predecessor_that_cannot_be_stopped_keeps_its_owner(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    other_requester: dict[str, str],
) -> None:
    del other_requester
    monkeypatch.setattr(runner_manager.RunnerManager, "kill", AsyncMock(side_effect=RuntimeError("止まらない")))
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        before = _place_of(agent_id)
        with pytest.raises(ActionableError, match="止まらない"):
            await _replace(asker, agent_id, caller)
        assert _place_of(agent_id) == before
        place.release.set()
        await ended(agent_id)


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_requester")
async def test_a_stop_after_a_crash_also_cancels_the_waiting_replacement(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        monkeypatch.setattr(runner_client, "_spawn_directly", lambda *_args: None)
        place.takes = False
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        before = _place_of(agent_id)
        replacing = asyncio.create_task(_replace(asker, agent_id, caller))
        await until(lambda: _rows("replace"))
        stopping = asyncio.create_task(agent_operations.kill(agent_id))
        await until(lambda: _rows("interrupt"))
        place.takes = True
        place.ensure()
        place.release.set()
        assert (await stopping)["status"] == "interrupted"
        with pytest.raises(ActionableError, match="中断"):
            await replacing
        await ended(agent_id)
    assert not any(_SUCCESSOR in prompt for prompt in place.prompts)
    assert (_state(agent_id)["state"], _place_of(agent_id)) == ("done", before)


@pytest.mark.parametrize("ended", [False, True])
def test_only_sends_of_the_current_conversation_are_carried(ended: bool) -> None:
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id="a2-one",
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

        def opened(conversation: str, opening: int) -> None:
            agents_db.update(connection, "a2-one", state="active", conv_id=conversation, opening=opening, resume={})
            agents_db.answer(connection, opening, {})

        def received(prompt: str, answer: dict[str, str]) -> int:
            message_id = agents_db.insert_message(connection, "a2-one", "send", {"prompt": prompt})
            agents_db.take(connection, message_id, "run")
            agents_db.answer(connection, message_id, answer)
            return message_id

        def replace(conversation: str) -> agents_replacement.Carried:
            message_id = agents_db.insert_message(
                connection, "a2-one", "replace", {"options": {}, "previous": {"caller": {}}, "fresh": True}
            )
            body = agents_replacement.take_replacement(connection, message_id, "run")
            assert body is not None
            opened(conversation, message_id)
            return body["carried"]

        opened("c1", 1)
        received("前のターン", {"delivery": "reply_started"})
        first = received("X", {"delivery": "reply_started"})
        second = received("Y", runner_answers.DELIVERED)
        assert replace("c2") == {"received": [first, second], "inherited": []}
        third = received("Z", {"delivery": "steered"})
        if ended:
            agents_db.add_result(connection, "a2-one", 1, {"status": "completed", "agent_message": "Zを処置した"})
        carried = replace("c3")
        assert carried["received"] == [third]
        assert carried["inherited"] == ([] if ended else [first, second])
        assert ("last_result" in carried) is ended
        section = agents_replacement.carried_section(connection, carried)
        assert ("さらに前の会話から引き継いだ伝言" in section) is not ended and "前のターン" not in section
        assert ("前任はこのターンを正常に終えている" in section) is ended
        assert ("Zを処置した" in section) is ended
        assert ("前任が処置する前に止まったものを含みうる" in section) is not ended


@pytest.mark.parametrize("last_status", [None, "interrupted", "completed"])
def test_carried_section_attaches_last_reply_only_when_the_last_turn_completed(last_status: str | None) -> None:
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id="a2-turn",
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
        agents_db.update(connection, "a2-turn", state="active", conv_id="c1", opening=1, resume={})
        agents_db.answer(connection, 1, {})
        agents_db.add_result(connection, "a2-turn", 1, {"status": "completed", "agent_message": "前のターンの応答"})

        body = f"更新の点検\n\n{agents_replies.POLICIES_HEADING}\n- 古い方針"
        message_id = agents_db.insert_message(connection, "a2-turn", "send", {"prompt": body})
        agents_db.take(connection, message_id, "run")
        agents_db.answer(connection, message_id, {"delivery": "reply_started"})
        if last_status is not None:
            agents_db.add_result(connection, "a2-turn", 2, {"status": last_status, "agent_message": "点検の担当を起動した"})

        carried = agents_replacement.carried(connection, "a2-turn")
        assert carried["received"] == [message_id]
        assert carried["inherited"] == []
        section = agents_replacement.carried_section(connection, carried)
        completed = last_status == "completed"
        assert ("last_result" in carried) is completed
        assert ("前任はこのターンを正常に終えている" in section) is completed
        assert ("点検の担当を起動した" in section) is completed
        assert ("前任が処置する前に止まったものを含みうる" in section) is not completed
        assert "前のターンの応答" not in section and "更新の点検" in section and "古い方針" not in section
        legacy_section = agents_replacement.carried_section(connection, {"received": [message_id], "inherited": []})
        assert "前任が処置する前に止まったものを含みうる" in legacy_section and "更新の点検" in legacy_section


@pytest.mark.parametrize("replacing", [False, True])
def test_a_direct_runner_outwaits_the_previous_one_only_for_a_replacement(
    monkeypatch: pytest.MonkeyPatch, replacing: bool
) -> None:
    waited: list[float] = []
    monkeypatch.setattr(runner, "HANDOVER_SECONDS", 0.0)
    monkeypatch.setattr(runner.time, "sleep", waited.append)
    monkeypatch.setattr(agents_db, "held", lambda _name: len(waited) < 3)
    request = {"kind": "replace", "taken_by": None}
    monkeypatch.setattr(agents_db, "open_requests", lambda *_args: [request] if replacing else [])
    runner._await_previous("a2-one")
    assert len(waited) == (3 if replacing else 0)
