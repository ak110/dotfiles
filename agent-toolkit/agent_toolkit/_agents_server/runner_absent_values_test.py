"""起動した側が渡した環境変数が、担当を動かす実行に届いていない時の扱い。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server import mcp_tools, runner_client
from agent_toolkit._common import agents_db
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import Place, conversation, ended, start_explore
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_NAME, _VALUE, _RECORD = "SERVICE_API_KEY", "dummy-value", "withheld_environment_absent"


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
    """終わった担当の中断と破棄は会話を動かさないため、値がないことを記録しない。  pyfltr: allow-comment"""
    place.skips_backoff = False
    place.release.set()
    async with conversation(tmp_path, monkeypatch, **{_NAME: _VALUE}) as (manager, _backend):
        agent_id = (await start_explore(manager, caller))["session_id"]
        await ended(agent_id)
    place.skips_backoff = True
    async with conversation(tmp_path, monkeypatch):
        assert (await mcp_tools.kill(agent_id))["status"] == "completed"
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
    """復旧と値のない追送では、届いていない変数の名前を1回だけ担当へ伝え、値が届けば伝えない。  pyfltr: allow-comment"""
    monkeypatch.setattr("agent_toolkit._agents_server.conversation_inputs.recorded", lambda *_arguments: True)
    place.skips_backoff = False
    place.release.set()
    async with conversation(tmp_path, monkeypatch, **{_NAME: _VALUE}) as (manager, _backend):
        agent_id = (await start_explore(manager, caller))["session_id"]
        await ended(agent_id)
    assert _RECORD not in caplog.text

    with agents_db.connect() as connection:
        # turnの途中でプロセスが止まった状態を作る。  # pyfltr: allow-comment
        agents_db.update(connection, agent_id, state="active")
    place.skips_backoff = True
    place.ensure()
    await ended(agent_id)
    assert len(place.prompts) == 2 and place.prompts[1].count(_NAME) == 1, "復旧で名前が届いていない"
    assert caplog.text.count(f"{_RECORD} agent={agent_id} names={_NAME}") == 1

    async with conversation(tmp_path, monkeypatch):
        assert (await mcp_tools.send_message(agent_id, "値なしで続ける"))["delivery"] == "reply_started"
        await ended(agent_id)
    assert place.prompts[2].count(_NAME) == 1 and "値なしで続ける" in place.prompts[2]

    place.skips_backoff = False
    async with conversation(tmp_path, monkeypatch, **{_NAME: _VALUE}):
        assert (await mcp_tools.send_message(agent_id, "値を渡して続ける"))["delivery"] == "reply_started"
        await ended(agent_id)
    assert "値を渡して続ける" in place.prompts[3] and _NAME not in place.prompts[3]
    assert caplog.text.count(_RECORD) == 2
    _assert_not_stored(caplog)
