from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import uuid
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    direct,
    legacy_service,
    runner_client,
    runner_wait,
    service_start_requests,
    steward,
)
from agent_toolkit._agents_server.operation_results import OperationRequest, OperationResult, OperationText
from agent_toolkit._atk import usage_control
from agent_toolkit._common import agents_db, connection_limit, runtime_environment, session_activity, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _REQUEST
from agent_toolkit._testing.runner_support import HAIKU, Engine, Place, ended, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "place")


@pytest.fixture(name="conversation_id")
def _conversation_id(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> str:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    for name in ("AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(legacy_service, "targets", lambda _caller, _session_id: [])
    monkeypatch.setattr(legacy_service, "directory", lambda _caller: tmp_path / "state" / "services" / "agents-server")
    identifier = str(uuid.uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", identifier)
    return identifier


@contextlib.asynccontextmanager
async def _tools(tmp_path: pathlib.Path, **environment: str) -> AsyncGenerator[direct.Operations]:
    kept = {name: os.environ[name] for name in ("PATH", "HOME", "CLAUDE_CODE_SESSION_ID")}
    tools = direct.Operations(runtime_environment.CallerContext(kept | environment, tmp_path))
    try:
        yield tools
    finally:
        await tools.close()


async def _call(tools: direct.Operations, name: str, **arguments: Any) -> dict[str, Any]:
    result = await tools.call(OperationRequest(name=name, arguments=arguments))
    assert isinstance(result, OperationResult)
    assert not result.is_error, result.text
    assert isinstance(result.value, dict)
    return result.value


async def _listed(tools: direct.Operations) -> dict[str, Any]:
    async with tools._conversations.bound() as conversation:
        return await conversation.listing(False)


async def _refused(tools: direct.Operations, name: str, **arguments: Any) -> str:
    result = await tools.call(OperationRequest(name=name, arguments=arguments))
    assert isinstance(result, OperationResult) and result.is_error
    return result.text


def _launch(cwd: pathlib.Path) -> dict[str, Any]:
    return {"cwd": str(cwd), "prompt": _REQUEST, "mode": "explore", "model_type": HAIKU}


@pytest.mark.asyncio
async def test_an_agent_outlives_the_connection_that_started_it(
    conversation_id: str, place: Place, tmp_path: pathlib.Path
) -> None:
    async with _tools(tmp_path) as first:
        started = await _call(first, "start", **_launch(tmp_path))
        agent_id = started["session_id"]
        assert agents_db.is_agent_id(agent_id) and started["root_session_id"] == conversation_id
    async with _tools(tmp_path) as second:
        [listed] = (await _listed(second))["sessions"]
        assert (listed["session_id"], listed["status"]) == (agent_id, "running")
        assert (await _call(second, "send_message", session_id=agent_id, prompt="続けて"))["delivery"]
        place.release.set()
        await ended(agent_id)
        assert runner_client.shown(agent_id)["status"] == "completed"
        await _call(second, "stop", session_id=agent_id)
        assert (await _listed(second))["sessions"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("conversation_id")
async def test_legacy_start_errors_keep_the_original_guidance(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reason = "旧サービスで受付済み\n次の操作: 同じ要求IDで照会する"

    def refuse(*_args: Any) -> dict[str, Any]:
        return {"isError": True, "content": [{"type": "text", "text": reason}]}

    async def status(*_args: Any, **_options: Any) -> None:
        raise OperationText(reason)

    monkeypatch.setattr(legacy_service, "targets", lambda *_args: ["legacy"])
    monkeypatch.setattr(legacy_service, "call", refuse)
    predecessor = str(uuid.uuid4())
    request_id = f"handoff-{predecessor}"
    async with _tools(tmp_path) as tools:
        assert await _refused(tools, "start_submit", request_id=request_id, arguments={"handoff_from": predecessor}) == reason
        monkeypatch.setattr(service_start_requests.StartRequests, "call", status)
        assert await _refused(tools, "start_status", request_id=request_id) == reason


@pytest.mark.asyncio
@pytest.mark.usefixtures("conversation_id")
async def test_an_accepted_start_is_listed_before_anyone_runs_it(place: Place, tmp_path: pathlib.Path) -> None:
    place.takes = False
    async with _tools(tmp_path) as first, _tools(tmp_path) as second:
        start = asyncio.create_task(_call(first, "start", **_launch(tmp_path)))
        await until(agents_db.rows)
        [listed] = (await _listed(second))["sessions"]
        assert agents_db.is_agent_id(listed["session_id"]) and listed["status"] == "starting"
        start.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await start


@pytest.mark.asyncio
@pytest.mark.usefixtures("conversation_id")
async def test_a_submitted_start_is_answered_by_another_process(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned: list[tuple[str, ...]] = []
    monkeypatch.setattr(usage_control, "review_due", lambda: True)
    monkeypatch.setattr(steward, "spawn", lambda *arguments, **_options: spawned.append(arguments))
    request_id = str(uuid.uuid4())
    async with _tools(tmp_path) as first:
        submit = {"request_id": request_id, "arguments": _launch(tmp_path)}
        accepted = await first.call(OperationRequest(name="start_submit", arguments=submit))
        assert isinstance(accepted, OperationResult) and not accepted.is_error, accepted
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: False)
    async with _tools(tmp_path) as second:
        while True:
            answer = await second.call(OperationRequest(name="start_status", arguments={"request_id": request_id}))
            assert isinstance(answer, OperationResult) and not answer.is_error, answer
            value = json.loads(answer.text)
            if value["request_status"] == "started":
                break
            await asyncio.sleep(0.05)
        [listed] = (await _listed(second))["sessions"]
        assert listed["session_id"] == value["session_id"] == agents_db.submitted_agent_id(request_id)
    assert spawned == [("allocation_review", str(tmp_path))]


@pytest.mark.asyncio
@pytest.mark.usefixtures("conversation_id")
async def test_a_submitted_start_takes_the_same_arguments_as_start(place: Place, tmp_path: pathlib.Path) -> None:
    arguments = {"role": "explore", "prompt": _REQUEST, "step": HAIKU, "params": {"対象": ["一", "二"], "回": 2, "無": None}}
    async with _tools(tmp_path) as tools:
        started = await _call(tools, "start", **arguments)
        accepted = await _call(tools, "start_submit", request_id=str(uuid.uuid4()), arguments=arguments)
        assert accepted["request_status"]
        await until(lambda: len(place.prompts) == 2)
        assert started["defaults"] == {"cwd": str(tmp_path)}
    for prompt in place.prompts:
        assert '対象: ["一", "二"]' in prompt and "回: 2" in prompt and "無" not in prompt.splitlines()[-1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("conversation_id")
async def test_a_start_nobody_takes_is_refused(place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    place.takes = False
    monkeypatch.setattr(runner_client, "TAKE_SECONDS", 0.05)
    async with _tools(tmp_path) as tools:
        text = await _refused(tools, "start", **_launch(tmp_path))
        assert "起動していません" in text and "次の操作: " in text
        assert (await _listed(tools))["sessions"] == []
    assert place.prompts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [False, True], ids=["running", "uncollected-result"])
@pytest.mark.parametrize("named", [False, True], ids=["all", "one"])
async def test_a_new_conversation_takes_over_the_agents_of_an_ended_one(
    conversation_id: str, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, finished: bool, named: bool
) -> None:
    activity = {"status": "稼働中"}
    monkeypatch.setattr(session_activity, "root_activity", lambda _session_id, **_options: activity)
    successor = str(uuid.uuid4())
    async with _tools(tmp_path) as tools:
        agent_id = (await _call(tools, "start", **_launch(tmp_path)))["session_id"]
    if finished:
        place.release.set()
        await ended(agent_id)
    request = {"session_id": agent_id} if named else {"predecessor_session_id": conversation_id}
    async with _tools(tmp_path, CLAUDE_CODE_SESSION_ID=successor) as other:
        assert (await _listed(other))["sessions"] == []
        assert "稼働中" in await _refused(other, "transfer_ownership", **request)
        activity["status"] = "終了"
        taken = await _call(other, "transfer_ownership", **request)
        assert taken["sessions"] == [{"session_id": agent_id, "owner": successor}]
        assert [row["session_id"] for row in (await _listed(other))["sessions"]] == [agent_id]
    place.release.set()
    await ended(agent_id)
    assert runner_wait.targets(conversation_id, "root.json", None) == []
    assert runner_wait.targets(successor, "root.json", None) == [agent_id]
    received: list[Any] = []
    monkeypatch.setattr(runner_wait.steward, "ensure_for_open_agents", lambda _connection: None)
    assert (
        runner_wait.collect([agent_id], lambda identifier, result, _notices: {"id": identifier, **result}, received.extend) == 1
    )
    [(_keys, row)] = received
    assert (row["id"], row["status"]) == (agent_id, "completed")
    assert runner_wait.targets(successor, "root.json", None) == []


def _conversation_of(agent_id: str) -> str:
    row = agents_db.read(agent_id)
    assert row is not None
    return row["conversation_id"]


def _agent_environment(agent_id: str) -> dict[str, str]:
    return {
        agents_db.AGENT_ENV: agent_id,
        "CLAUDE_CODE_SESSION_ID": _conversation_of(agent_id),
        "AGENT_TOOLKIT_OWNER_SESSION": os.environ["CLAUDE_CODE_SESSION_ID"],
    }


def _refuse_child_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """終わった子の結果は先に親へ渡るため、親へ送れずに上流が引き取る場面を作る。 pyfltr: allow-comment(判断の理由)"""
    monkeypatch.setattr(Engine, "send_message", AsyncMock(side_effect=RuntimeError("会話を再開できない")))


@pytest.mark.asyncio
@pytest.mark.usefixtures("conversation_id")
@pytest.mark.parametrize("known", ["agent", "conversation"])
async def test_another_agent_takes_over_the_children_of_an_ended_agent(
    place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, known: str
) -> None:
    _refuse_child_results(monkeypatch)
    async with _tools(tmp_path) as tools:
        former = (await _call(tools, "start", **_launch(tmp_path)))["session_id"]
        successor = (await _call(tools, "start", **_launch(tmp_path)))["session_id"]
    async with _tools(tmp_path, **_agent_environment(former)) as tools:
        child = (await _call(tools, "start", **_launch(tmp_path)))["session_id"]
    predecessor = former if known == "agent" else _conversation_of(former)
    async with _tools(tmp_path, **_agent_environment(successor)) as tools:
        assert "稼働中" in await _refused(tools, "transfer_ownership", predecessor_session_id=predecessor)
        for unknown in (str(uuid.uuid4()), "a2-unknown"):
            assert "終了を確認できません" in await _refused(tools, "transfer_ownership", predecessor_session_id=unknown)
        own = await _call(tools, "transfer_ownership", predecessor_session_id=successor)
        assert own["sessions"] == [] and own["skipped"][0]["reason"] == "自分が起動した子"
        place.release.set()
        for agent_id in (child, former, successor):
            await ended(agent_id)
        assert runner_wait.targets("", "", None, parent=successor) == []
        taken = await _call(tools, "transfer_ownership", predecessor_session_id=predecessor)
        assert [row["session_id"] for row in taken["sessions"]] == [child]
        again = await _call(tools, "transfer_ownership", predecessor_session_id=predecessor)
        assert again["sessions"] == []
    assert runner_wait.targets("", "", None, parent=former) == []
    assert runner_wait.targets("", "", None, parent=successor) == [child]
    received: list[Any] = []
    monkeypatch.setattr(runner_wait.steward, "ensure_for_open_agents", lambda _connection: None)
    assert runner_wait.collect([child], lambda identifier, result, _notices: {"id": identifier, **result}, received.extend) == 1
    assert received[0][1]["status"] == "completed"
    assert runner_wait.targets("", "", None, parent=successor) == []


@pytest.mark.asyncio
async def test_the_conversations_of_codex_are_kept_apart(conversation_id: str, place: Place, tmp_path: pathlib.Path) -> None:
    del conversation_id, place
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    async with (
        _tools(tmp_path, CLAUDE_CODE_SESSION_ID="", CODEX_THREAD_ID=first) as own,
        _tools(tmp_path, CLAUDE_CODE_SESSION_ID="", CODEX_THREAD_ID=second) as other,
    ):
        agent_id = (await _call(own, "start", **_launch(tmp_path)))["session_id"]
        assert (await _listed(other))["sessions"] == []
        assert [row["session_id"] for row in (await _listed(own))["sessions"]] == [agent_id]


@pytest.mark.asyncio
async def test_a_top_level_antigravity_shell_owns_the_agents_it_starts(
    conversation_id: str, place: Place, tmp_path: pathlib.Path
) -> None:
    del conversation_id, place
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    async with (
        _tools(tmp_path, CLAUDE_CODE_SESSION_ID="", ANTIGRAVITY_CONVERSATION_ID=first) as own,
        _tools(tmp_path, CLAUDE_CODE_SESSION_ID="", ANTIGRAVITY_CONVERSATION_ID=second) as other,
    ):
        started = await _call(own, "start", **_launch(tmp_path))
        assert started["root_session_id"] == first
        assert (await _listed(other))["sessions"] == []
        assert [row["session_id"] for row in (await _listed(own))["sessions"]] == [started["session_id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "reason"),
    [
        ({"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, "この会話は委譲先ですが"),
        (
            {"AGENT_TOOLKIT_DELEGATED_SESSION": "1", "AGENT_TOOLKIT_STATUS_HOST_SESSION": "writer-value"},
            "この会話は委譲先ですが",
        ),
        ({"AGENT_TOOLKIT_STATUS_HOST_SESSION": "writer-value"}, "環境変数どうしが食い違う"),
    ],
)
async def test_a_refused_antigravity_start_names_its_reason_without_values(
    conversation_id: str, place: Place, tmp_path: pathlib.Path, environment: dict[str, str], reason: str
) -> None:
    del conversation_id, place
    async with _tools(
        tmp_path, CLAUDE_CODE_SESSION_ID="", ANTIGRAVITY_CONVERSATION_ID="conversation-value", **environment
    ) as tools:
        refused = await _refused(tools, "start", **_launch(tmp_path))
    assert reason in refused
    assert not any(value in refused for value in ("conversation-value", "writer-value"))
    assert not agents_db.exists() or not agents_db.rows()


@pytest.mark.asyncio
async def test_the_upstream_conversation_takes_over_a_result_its_ended_agent_left(
    conversation_id: str, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_child_results(monkeypatch)
    async with _tools(tmp_path) as tools:
        parent = (await _call(tools, "start", **_launch(tmp_path)))["session_id"]
        async with _tools(tmp_path, **_agent_environment(parent)) as inner:
            child = (await _call(inner, "start", **_launch(tmp_path)))["session_id"]
        place.release.set()
        for agent_id in (child, parent):
            await ended(agent_id)
        assert agents_db.parents_ended() == {child: parent}
        taken = await _call(tools, "transfer_ownership", predecessor_session_id=parent, session_id=child)
    assert [row["session_id"] for row in taken["sessions"]] == [child]
    assert child in runner_wait.targets(conversation_id, "root.json", None)
    assert agents_db.parents_ended() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [False, True], ids=["unread", "read-by-its-launcher"])
async def test_a_submitted_start_that_failed_before_its_parent_ended_reaches_the_upstream(
    conversation_id: str, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, read: bool
) -> None:
    _refuse_child_results(monkeypatch)
    request_id = str(uuid.uuid4())
    async with _tools(tmp_path) as tools:
        parent = (await _call(tools, "start", **_launch(tmp_path)))["session_id"]
        place.start_error = RuntimeError("起動を拒否した")
        async with _tools(tmp_path, **_agent_environment(parent)) as inner:
            await _call(inner, "start_submit", request_id=request_id, arguments=_launch(tmp_path))
            await until(lambda: any(agent.state == "closed" for agent in agents_db.launched()))
            if read:
                for _ in range(2):
                    assert (await _call(inner, "start_status", request_id=request_id))["request_status"] == "failed"
        place.release.set()
        await ended(parent)
        if read:
            assert agents_db.unsettled_children(parent) == [] == agents_db.orphaned_failures(conversation_id)
            assert runner_wait.targets("", "", None, parent=parent) == []
            return
        [child] = [agent.agent_id for agent in agents_db.launched() if agent.agent_id != parent]
        assert [row["session_id"] for row in agents_db.unsettled_children(parent)] == [child]
        assert [row["session_id"] for row in agents_db.orphaned_failures(conversation_id)] == [child]
        taken = await _call(tools, "transfer_ownership", predecessor_session_id=parent, session_id=child)
        async with _tools(tmp_path, **_agent_environment(parent)) as inner:
            assert (await _call(inner, "start_status", request_id=request_id))["request_status"] == "failed"
    assert [row["session_id"] for row in taken["sessions"]] == [child]
    assert agents_db.orphaned_failures(conversation_id) == [] == agents_db.unsettled_children(parent)
    assert child in runner_wait.targets(conversation_id, "root.json", None)


@pytest.mark.asyncio
async def test_a_descendant_keeps_the_reset_credit_after_its_parent_reconnects(
    conversation_id: str, tmp_path: pathlib.Path
) -> None:
    del conversation_id
    given = connection_limit.subscription_only("codex", {})
    async with _tools(tmp_path, **given) as first:
        await _listed(first)
    launched: list[dict[str, str]] = []

    async def start(*_args: Any, **_options: Any) -> dict[str, Any]:
        launched.append(dict(runtime_environment.environment()))
        raise ActionableError("起動の直前で止める", next_action="なし")

    async with _tools(tmp_path) as second:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(runner_client, "start", start)
            assert "起動の直前" in await _refused(second, "start", **_launch(tmp_path))
    [environment] = launched
    assert {name: environment.get(name) for name in given} == given
