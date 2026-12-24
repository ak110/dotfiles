"""満員で断られた起動と、空いた後の頼み直しと、満員でも止まらない仕事を、公開の操作から確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import uuid
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    admission,
    agents_wait,
    mcp_tools,
    mcp_transport,
    runner,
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


def _limit(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(value, "試験"))


@pytest.mark.asyncio
async def test_refused_start_creates_nothing_and_the_wait_ends_when_it_can_be_requested_again(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """ほかの会話の担当だけで満員でも、担当を持たない側が空きを待ち、始められる。  pyfltr: allow-comment"""
    monkeypatch.setattr(agents_wait, "_VACANCY_SECONDS", 0.05)
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _kind: 60.0)
    _limit(monkeypatch, 0)
    checks: list[str] = []
    vacancy = admission.vacancy
    monkeypatch.setattr(admission, "vacancy", lambda key, root: checks.append(key) or vacancy(key, root))
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        with pytest.raises(ActionableError, match="満員のため") as refused:
            await start_explore(manager, caller)
        assert refused.value.next_action is not None and "`atk agents wait`" in refused.value.next_action
        assert agents_db.rows() == [] and place.threads == []
        waiting = asyncio.create_task(asyncio.to_thread(_wait, capsys))
        await until(lambda: waiting.done() or len(checks) >= 2)
        assert not waiting.done(), "空きを待たずに終わった"
        _limit(monkeypatch, 1)
        code, out = await waiting
        assert code == 0 and json.loads(out)["status"] == "vacancy", out
        agent_id = (await start_explore(manager, caller))["session_id"]
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and "vacancy" not in out and len(place.prompts) == 1


@pytest.mark.asyncio
async def test_wait_that_reaches_its_limit_while_full_says_to_wait_again(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del place
    _limit(monkeypatch, 0)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        with pytest.raises(ActionableError):
            await start_explore(manager, caller)
        monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _kind: 0.1)
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 3 and "空きを待つ" in json.loads(out)["next_action"]


@pytest.mark.asyncio
async def test_refusal_is_recorded_where_the_wait_of_the_same_conversation_holds_its_lock(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """食い違うと、空きを待つだけの親を作業中に数え、上限まで埋まった親の全員が止まる。  pyfltr: allow-comment"""
    del place
    _limit(monkeypatch, 0)
    seen: list[bool] = []

    def announce(self: agents_wait._Route, _now: float) -> bool:
        assert self.asker is not None
        refusal = admission._refusals(self.state_root)[self.asker]
        seen.append(admission._wait_running(refusal["root"], refusal["writer"], self.state_root))
        return True

    monkeypatch.setattr(agents_wait._Route, "announce_vacancy", announce)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        with pytest.raises(ActionableError):
            await start_explore(manager, caller)
        await asyncio.to_thread(_wait, capsys)
    assert seen == [True]


async def _launch(params: CallToolRequestParams) -> Any:
    try:
        return CallToolResult(content=[], structured_content=dict(await mcp_tools.start(**(params.arguments or {}))))
    except ActionableError as error:
        refusal = mcp_transport.ToolError(error.message)
        refusal.__cause__ = error
        return mcp_transport._refusal(refusal)


@pytest.mark.asyncio
async def test_submission_refused_while_full_leaves_no_request_and_the_same_id_starts_later(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = service_start_requests.StartRequests(tmp_path / "submissions", service_transport.process_identity(os.getpid()))
    request_id = str(uuid.uuid4())
    arguments = {"cwd": str(caller), "prompt": _REQUEST, "mode": "delegate", "model_type": HAIKU}
    submission = {"request_id": request_id, "arguments": {**arguments, "model_override": "user_instruction"}}
    place.release.set()

    async def call(tool: str, **options: Any) -> CallToolResult:
        return await requests.call("root-session", CallToolRequestParams(name=tool, arguments=options), _launch)

    async with conversation(tmp_path, monkeypatch):
        _limit(monkeypatch, 0)
        for _ in range(2):
            refused = await call("start_submit", **submission)
            value = refused.structured_content or {}
            assert refused.is_error and value["request_status"] == "full"
            assert "同じ要求IDで出し直せる" in value["next_action"] and "試験" in value["diagnostics"][0]
        inquiry = await call("start_status", request_id=request_id)
        assert (inquiry.structured_content or {})["request_status"] == "not_found"
        _limit(monkeypatch, 1)
        accepted = (await call("start_submit", **submission)).structured_content or {}
        assert accepted["request_status"] in {"pending", "started"}
        await until(lambda: agents_db.rows() and agents_db.rows()[0]["status"] == "completed")
        await requests.close()
    assert len(place.prompts) == 1


@pytest.mark.asyncio
async def test_full_limit_never_holds_sends_resumes_and_replacements(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, _message_id: True)
    async with conversation(tmp_path, monkeypatch) as (_manager, _backend):
        started = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        _limit(monkeypatch, 0)
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        place.ensure()
        await until(lambda: len(place.prompts) == 2)
        place.release.set()
        await ended(agent_id)
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        assert (await mcp_tools.start(handoff_from=agent_id))["session_id"] == agent_id
        await ended(agent_id)
    assert len(place.prompts) == 4
