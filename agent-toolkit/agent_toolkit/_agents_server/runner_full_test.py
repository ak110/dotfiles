from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import shlex
import uuid
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    admission,
    agent_operations,
    agents_wait,
    codex_protocol,
    runner,
    service_start_requests,
    service_transport,
    session_handoff,
    tool_arguments,
)
from agent_toolkit._agents_server.operation_results import OperationRequest, OperationResult
from agent_toolkit._atk import runner_records_port
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import agents_db, delegated_session
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _raise_disk_full(*_args: Any, **_options: Any) -> None:
    raise OSError("容量不足")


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
    monkeypatch.setattr(agents_wait, "_VACANCY_SECONDS", 0.05)
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _kind: 60.0)
    _limit(monkeypatch, 0)
    checks: list[str] = []
    vacancy = admission.vacancy
    monkeypatch.setattr(admission, "vacancy", lambda key, root: checks.append(key) or vacancy(key, root))
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        with pytest.raises(ActionableError, match="満員のため") as refused:
            await start_explore(asker, caller)
        assert refused.value.next_action is not None and "`atk agents wait`" in refused.value.next_action
        assert agents_db.rows() == [] and place.threads == []
        waiting = asyncio.create_task(asyncio.to_thread(_wait, capsys))
        await until(lambda: waiting.done() or len(checks) >= 2)
        assert not waiting.done(), "空きを待たずに終わった"
        _limit(monkeypatch, 1)
        code, out = await waiting
        assert code == 0 and json.loads(out)["status"] == "vacancy", out
        agent_id = (await start_explore(asker, caller))["session_id"]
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
    async with conversation(tmp_path, monkeypatch) as asker:
        with pytest.raises(ActionableError):
            await start_explore(asker, caller)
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
    del place
    _limit(monkeypatch, 0)
    seen: list[bool] = []

    def announce(self: agents_wait._Route, _now: float) -> bool:
        assert self.asker is not None
        refusal = admission._refusals(self.state_root)[self.asker]
        seen.append(admission._wait_running(refusal["root"], refusal["writer"], self.state_root))
        return True

    monkeypatch.setattr(agents_wait._Route, "announce_vacancy", announce)
    async with conversation(tmp_path, monkeypatch) as asker:
        with pytest.raises(ActionableError):
            await start_explore(asker, caller)
        await asyncio.to_thread(_wait, capsys)
    assert seen == [True]


async def _launch(params: OperationRequest) -> Any:
    try:
        return OperationResult(await agent_operations.start(**params.arguments))
    except ActionableError as error:
        return OperationResult.refused(error.message, error)


@pytest.mark.asyncio
async def test_submission_refused_while_full_leaves_no_request_and_the_same_id_starts_later(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = service_start_requests.StartRequests(tmp_path / "submissions", service_transport.process_identity(os.getpid()))
    request_id = str(uuid.uuid4())
    arguments = {"cwd": str(caller), "prompt": _REQUEST, "mode": "delegate", "model_type": HAIKU}
    submission = {"request_id": request_id, "arguments": {**arguments, "model_override": "user_instruction"}}
    place.release.set()

    async def call(tool: str, **options: Any) -> OperationResult:
        return await requests.call("root-session", OperationRequest(name=tool, arguments=options), _launch)

    async with conversation(tmp_path, monkeypatch):
        _limit(monkeypatch, 0)
        for _ in range(2):
            refused = await call("start_submit", **submission)
            value = refused.value or {}
            assert refused.is_error and value["request_status"] == "full"
            assert "同じ要求IDで出し直せる" in value["next_action"] and "試験" in value["diagnostics"][0]
        inquiry = await call("start_status", request_id=request_id)
        assert (inquiry.value or {})["request_status"] == "not_found"
        _limit(monkeypatch, 1)
        accepted = (await call("start_submit", **submission)).value or {}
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
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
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
        assert (await agent_operations.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        assert (await agent_operations.start(handoff_from=agent_id))["session_id"] == agent_id
        await ended(agent_id)
    assert len(place.prompts) == 4


@pytest.mark.asyncio
async def test_a_successor_can_repeat_the_starts_refused_to_its_predecessor(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(json.dumps({"supervisor_id": "root-session"}), encoding="utf-8")
    place.release.set()
    body = "- 1件目の'題材'を調べる\n- $HOMEは展開しない"
    params = {"対象": "a b", "一覧": ["1", "2"]}
    works: list[dict[str, Any]] = [
        {"prompt": body, "role": "explore", "label": "survey-a", "params": params, "claude_quota_override": "返事を待つ"},
        {"prompt": _REQUEST, "role": "explore"},
        {"prompt": f"{_REQUEST}の続き", "role": "explore"},
    ]

    def waiting() -> list[dict[str, Any]]:
        parser = argparse.ArgumentParser()
        tool_arguments.add_flags(parser, tool_arguments.START)
        commands = [shlex.split(command) for _at, command in runner_records_port.refused_starts("root-session")]
        assert all(command[:3] == ["atk", "agents", "start"] for command in commands)
        return [tool_arguments.given(parser.parse_args(command[3:]), tool_arguments.START) for command in commands]

    async with conversation(tmp_path, monkeypatch):
        _limit(monkeypatch, 0)
        with pytest.raises(ActionableError):
            await agent_operations.start(str(caller), **works[0])
        assert waiting() == [], "オーケストレーターでない会話の断りを、後任へ渡した"
    async with conversation(tmp_path, monkeypatch, **{delegated_session.RERUN_CALLER: "a2-orchestrator"}):
        for work in [*works, works[0]]:
            with pytest.raises(ActionableError, match="満員のため") as refused:
                await agent_operations.start(str(caller), **work)
            assert "段取りへ書き写さない" in (refused.value.next_action or "")
        expected = [{**work, "cwd": str(caller)} for work in works]
        assert sorted(waiting(), key=str) == sorted(expected, key=str), "頼み直しで控えが重なったか、引数が欠けた"
        admission.forget_declined_starts("root-session")
        assert len(waiting()) == 3, "空きを知らせる前に控えを外した"

        _limit(monkeypatch, 9)
        await agent_operations.start(str(caller), **{**works[0], "prompt": "言い直した依頼"})
        place.start_error = codex_protocol.StartCandidateUnavailable("候補を使えない")
        with pytest.raises(ActionableError, match="no available model candidates"):
            await agent_operations.start(str(caller), **works[1])
        place.start_error = None
        assert waiting() == expected[1:], "全候補が断られた仕事の控えを外した"
        with monkeypatch.context() as patch, pytest.raises(OSError):
            patch.setattr(agents_db, "create", _raise_disk_full)
            await agent_operations.start(str(caller), **works[1])
        assert waiting() == expected[1:], "保存できなかった仕事の控えを外した"
        await agent_operations.start(str(caller), **works[1], claude_quota_override="仕上げ", step="chores")
        assert waiting() == [expected[2]], "条件を変えて始めた仕事の控えが残った"
        with admission.vacancy("root-session") as vacant:
            assert vacant
        assert waiting() == [expected[2]], "知らせただけで控えを外した"
        admission.forget_declined_starts("root-session")
        assert waiting() == []
