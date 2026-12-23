"""応答を待たずに受け付けた起動と交代の失敗が、頼んだ側の待機へ届くことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import pathlib

import pytest

from agent_toolkit._agents_server import admission, mcp_tools, runner, runner_client, session_handoff
from agent_toolkit._common import agents_db
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.parametrize("awaited", [False, True])
@pytest.mark.parametrize("cause", ["stopped", "refused", "not-taken"])
async def test_failed_start_reaches_the_wait_of_the_caller_that_did_not_wait_for_the_reply(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cause: str,
    awaited: bool,
) -> None:
    if cause == "stopped":
        # 起動を引き受けた後、会話が始まる前にプロセスが止まった担当。  # pyfltr: allow-comment
        place.takes = False
    elif cause == "refused":
        place.start_error = RuntimeError("起動を拒否した")
    else:
        place.takes = False
        monkeypatch.setattr(runner_client, "TAKE_SECONDS", 0.0)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        with admission.REPLY_AWAITED.set(awaited):
            starting = asyncio.create_task(start_explore(manager, caller))
        if cause == "stopped":
            await until(agents_db.rows)
            with agents_db.connect() as connection:
                (agent,) = connection.execute("SELECT id FROM agents").fetchall()
                agents_db.take(connection, 1, "stopped-run")
                connection.execute("UPDATE agents SET run_id='stopped-run'")
            await asyncio.to_thread(runner.run, agent["id"])
        with pytest.raises(ActionableError):
            await starting
        code, out = await asyncio.to_thread(_wait, capsys)
    assert ("受け付けた起動が失敗し" in out) is not awaited, out
    assert awaited or code == 0 and "次の操作" in out and place.prompts == []


@pytest.mark.asyncio
async def test_failed_replacement_reaches_the_wait_of_the_caller_that_did_not_wait_for_the_reply(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        started = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        await ended(started["session_id"])
        assert (await asyncio.to_thread(_wait, capsys))[0] == 0
        place.start_error = RuntimeError("起動を拒否した")
        with admission.REPLY_AWAITED.set(False), pytest.raises(ActionableError):
            await mcp_tools.start(handoff_from=started["session_id"])
        await ended(started["session_id"])
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and "受け付けた交代が失敗し" in out, out
