from __future__ import annotations

import logging
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    manager_send,
    manager_start_lifecycle,
    runner_client,
    runner_manager,
    steward,
)
from agent_toolkit._common import agents_db
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_NAME, _VALUE, _RECORD = "SERVICE_API_KEY", "dummy-value", "withheld_environment_absent"


@pytest.fixture(autouse=True)
def _keep_information(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=runner_manager._LOG.name)  # noqa: SLF001


def _assert_ordinary(caplog: pytest.LogCaptureFixture) -> None:
    levels = {record.levelno for record in caplog.records if _RECORD in record.getMessage()}
    assert levels == {logging.INFO}, "仕様どおりの動作を、ログの点検が障害の候補にする"


def _assert_not_stored(caplog: pytest.LogCaptureFixture) -> None:
    with agents_db.connect() as connection:
        assert _VALUE not in "".join(connection.iterdump())
    assert _VALUE not in caplog.text


async def test_stopping_an_ended_agent_does_not_report_absent_values(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    place.skips_backoff = False
    place.release.set()
    async with conversation(tmp_path, monkeypatch, **{_NAME: _VALUE}) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
    place.skips_backoff = True
    async with conversation(tmp_path, monkeypatch):
        assert (await agent_operations.kill(agent_id))["status"] == "completed"
        await ended(agent_id)
        await runner_client.stop(agent_id)
        await ended(agent_id)
    assert (agents_db.read(agent_id) or {})["status"] == "completed"
    assert _RECORD not in caplog.text and len(place.prompts) == 1
    _assert_not_stored(caplog)


async def test_absent_values_are_named_to_the_agent_until_they_are_supplied(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("agent_toolkit._agents_server.conversation_inputs.recorded", lambda *_arguments: True)
    place.skips_backoff = False
    place.release.set()
    async with conversation(tmp_path, monkeypatch, **{_NAME: _VALUE}) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
    assert _RECORD not in caplog.text

    with agents_db.connect() as connection:
        agents_db.update(connection, agent_id, state="active")
    place.skips_backoff = True
    place.ensure()
    await until(lambda: len(place.prompts) == 2)
    await ended(agent_id)
    assert len(place.prompts) == 2 and place.prompts[1].count(_NAME) == 1, "復旧で名前が届いていない"
    assert caplog.text.count(f"{_RECORD} agent={agent_id} names={_NAME}") == 1

    async with conversation(tmp_path, monkeypatch):
        assert (await agent_operations.send_message(agent_id, "値なしで続ける"))["delivery"] == "reply_started"
        await ended(agent_id)
    assert place.prompts[2].count(_NAME) == 1 and "値なしで続ける" in place.prompts[2]

    place.skips_backoff = False
    async with conversation(tmp_path, monkeypatch, **{_NAME: _VALUE}):
        assert (await agent_operations.send_message(agent_id, "値を渡して続ける"))["delivery"] == "reply_started"
        await ended(agent_id)
    assert "値を渡して続ける" in place.prompts[3] and _NAME not in place.prompts[3]
    assert caplog.text.count(_RECORD) == 2
    _assert_ordinary(caplog)
    _assert_not_stored(caplog)


async def test_a_start_without_the_values_names_them_to_the_agent(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(steward, "spawn", lambda _module, agent_id, **_options: place.run(agent_id))
    place.skips_backoff = False
    place.release.set()
    async with conversation(tmp_path, monkeypatch, **{_NAME: _VALUE}) as asker:
        await ended((await start_explore(asker, caller))["session_id"])
    assert len(place.prompts) == 1 and place.prompts[0].count(_NAME) == 1
    assert caplog.text.count(_RECORD) == 1
    _assert_not_stored(caplog)


async def test_absent_values_are_named_in_every_text_the_run_hands_over(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts: list[str] = []

    async def take(_self: Any, _target: str, prompt: str, **_arguments: Any) -> dict[str, Any]:
        prompts.append(prompt)
        return {"delivery": "reply_failed", "label": None}

    monkeypatch.setattr(manager_send.ManagerSend, "_deliver_message", take)
    monkeypatch.setattr(manager_start_lifecycle.ManagerStartLifecycle, "_start_until_initialized", take)
    manager = object.__new__(runner_manager.RunnerManager)
    manager._agent_id, manager.request_id, manager.absent, manager._absent_logged = "a2-test", None, (_NAME,), False  # noqa: SLF001
    for engine in ("codex", "claude"):
        await manager._start_until_initialized(engine, "始める")  # noqa: SLF001
    for _ in range(2):
        await manager._deliver_message("conversation", "続ける")  # noqa: SLF001
    assert [prompt.count(_NAME) for prompt in prompts] == [1, 1, 1, 1]
