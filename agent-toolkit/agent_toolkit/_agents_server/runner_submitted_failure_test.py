"""応答を待たずに受け付けた起動と交代の失敗が、頼んだ側の待機へ届くことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import uuid
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    admission,
    mcp_tools,
    mcp_transport,
    runner,
    runner_client,
    service_start_requests,
    service_transport,
    session_handoff,
)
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
    (agent,) = agents_db.launched()
    closed = runner_client.shown(agent.agent_id, False, None)
    assert closed["status"] == "failed" and closed["error"]["message"] and (awaited or '"status":"failed"' in out)


async def _launch(params: CallToolRequestParams) -> Any:
    return CallToolResult(content=[], structured_content=dict(await mcp_tools.start(**(params.arguments or {}))))


@pytest.mark.asyncio
@pytest.mark.parametrize("receiver_stops", [False, True])
@pytest.mark.parametrize("fails", [False, True])
async def test_submitted_replacement_is_accepted_before_a_slot_opens_and_settles_once(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fails: bool,
    receiver_stops: bool,
) -> None:
    """受付のプロセスが終わっても、照会と待機が同じ成否と次の操作を答え、同じ要求で2回交代しない。  pyfltr: allow-comment"""
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    working = 0
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "試験"))
    monkeypatch.setattr(admission, "observe", lambda *_args, **_kwargs: admission.Observation(working, 0, 0))
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.01)
    place.release.set()
    process = service_transport.process_identity(os.getpid())
    requests = service_start_requests.StartRequests(tmp_path / "submissions", process)
    async with conversation(tmp_path, monkeypatch):
        started = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id, request_id = started["session_id"], str(uuid.uuid4())
        await ended(agent_id)
        assert (await asyncio.to_thread(_wait, capsys))[0] == 0
        working = 1

        async def call(tool: str, **arguments: Any) -> dict[str, Any]:
            params = CallToolRequestParams(name=tool, arguments={"request_id": request_id, **arguments})
            return (await requests.call("root-session", params, _launch)).structured_content or {}

        submission = {"arguments": {"handoff_from": agent_id}}
        accepted = asyncio.create_task(call("start_submit", **submission))
        try:
            await until(lambda: list(admission.admission_directory(None).glob("*.json")))
            done, _ = await asyncio.wait({accepted}, timeout=5)
            assert done, "空きが出るまで受け付けを返さない"
            assert accepted.result()["request_status"] == "pending"
            if receiver_stops:
                await requests.close()
                path = requests.directory / request_id
                path.write_text(json.dumps({**json.loads(path.read_text()), "process": "1:0"}), encoding="utf-8")
            assert (await call("start_status"))["request_status"] == "pending"
            again = {"request_id": str(uuid.uuid4())}
            for tool, extra in (("start_submit", submission), ("start_status", {})):
                duplicate = await call(tool, **again, **extra)
                assert duplicate["request_status"] == "failed"
                assert duplicate["next_action"].startswith("交代を頼み直さず、`atk agents wait`で新しい会話の結果を待つ")
            place.start_error = RuntimeError("起動を拒否した") if fails else None
        finally:
            working = 0
        await ended(agent_id)
        settled = await call("start_status")
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0
        if fails:
            assert settled["request_status"] == "failed" and "起動を拒否した" in settled["diagnostics"][0]
            assert "新しい要求ID" in settled["next_action"] and settled["next_action"] in out, (settled, out)
        else:
            assert (settled["request_status"], settled["session_id"]) == ("started", agent_id) and "依頼2件" in out
        prompts = len(place.prompts)
        assert (await call("start_submit", **submission))["request_status"] == settled["request_status"]
        await requests.close()
    assert len(place.prompts) == prompts == (1 if fails else 2)


async def _launch_through_transport(params: CallToolRequestParams) -> Any:
    try:
        return await _launch(params)
    except ActionableError as error:
        refusal = ToolError(error.message)
        refusal.__cause__ = error
        return mcp_transport._refusal(refusal)


@pytest.mark.asyncio
@pytest.mark.parametrize("launch", [_launch, _launch_through_transport])
async def test_submitted_replacement_refused_before_it_is_saved_can_be_requested_again(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, launch: Any
) -> None:
    requests = service_start_requests.StartRequests(tmp_path / "submissions", service_transport.process_identity(os.getpid()))
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        started = await start_explore(manager, caller)
        params = CallToolRequestParams(
            name="start_submit",
            arguments={"request_id": str(uuid.uuid4()), "arguments": {"handoff_from": started["session_id"]}},
        )
        refused = (await requests.call("root-session", params, launch)).structured_content or {}
        assert refused["request_status"] == "failed" and "前任は実行中" in refused["diagnostics"][0]
        assert refused["next_action"].startswith("前任の終了を") and "新しい要求ID" in refused["next_action"]
        place.release.set()
        await ended(started["session_id"])


@pytest.mark.parametrize("stopped", [False, True])
def test_start_that_fails_after_its_conversation_was_shown_is_not_shown_as_running(stopped: bool) -> None:
    with agents_db.connect() as connection:
        opening = agents_db.create(
            connection,
            agent_id="a2-lost",
            owner_root="root-session",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            cwd="/",
            caller={},
            plugin_root="/",
            launch={"reply_awaited": False},
            row={"turn_seq": 1, "status": "running"},
        )
        agents_db.update(connection, "a2-lost", state="active", conv_id="c", opening=opening)
        if stopped:
            agents_db.post(connection, "a2-lost", "close", {})
        agents_db.update(
            connection, "a2-lost", state="closed", answers={opening: {"error": {"message": "起動の途中で止まった"}}}
        )
    shown = runner_client.shown("a2-lost", False, None)
    assert shown["status"] == ("interrupted" if stopped else "failed")
    assert shown["error"] == {"message": "起動の途中で止まった"}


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
