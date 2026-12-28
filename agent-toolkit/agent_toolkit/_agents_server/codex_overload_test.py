from __future__ import annotations

import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    codex,
    codex_auto_reset,
    codex_reset,
    resume_waits,
    runner_manager,
    state,
    turn_state,
    wait_summary,
)
from agent_toolkit._atk import config
from agent_toolkit._common import agents_db, codex_usage_limit
from agent_toolkit._testing.agents_server_support import FakeBackend, FakeCodexClient, install_backend
from agent_toolkit._testing.codex_backend_support import _completed_turn, _InspectableAppServerManager, _overloaded_turn
from agent_toolkit._testing.runner_support import add_child

pytestmark = pytest.mark.usefixtures("codex_stable_plugin_roots")


@pytest.mark.asyncio
async def test_overloaded_turn_after_availability_check_holds_result_and_reports_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1", turn_seq=1)
    session.availability_checked = True
    client = FakeCodexClient()
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        monkeypatch.setitem(manager._clients, session.session_id, client)
        await manager.handle_notification(_overloaded_turn(session))

        assert not manager._archive_tasks
        assert session.result_available is False
        assert session.awaiting_auto_resume is True
        assert session.status == "running"
        assert session.pending_result is not None
        assert session.pending_result["status"] == "failed"
        assert session.overload_resume_count == 1
        assert session.overload_resume_at is not None
        assert session.api_error is not None
        assert session.api_error["type"] == "serverOverloaded"
        assert session.api_error["http_status"] is None
        assert session.api_error["count"] == 1
        await manager.close()


@pytest.mark.asyncio
async def test_overloaded_reply_turn_is_held_even_before_flag(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-2", turn_seq=2)
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        await manager.handle_notification(_overloaded_turn(session))

        assert session.awaiting_auto_resume is True
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("availability_checked", "error_info", "resume_count"),
    [
        (False, "serverOverloaded", 0),
        (True, "usageLimitExceeded", 0),
        (True, "rateLimitExceeded", 0),
        (True, "serverOverloaded", len(resume_waits.OVERLOAD_RESUME_DELAYS_SECONDS)),
    ],
)
async def test_turn_outside_overload_resume_is_published_as_failed(
    tmp_path: pathlib.Path, availability_checked: bool, error_info: str, resume_count: int
) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1", turn_seq=1)
    session.availability_checked = availability_checked
    for _ in range(resume_count):
        session.advance_overload_retry()
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        await manager.handle_notification(_overloaded_turn(session, error_info))

        assert session.result_available is True
        assert session.status == "failed"
        assert session.error["codexErrorInfo"] == error_info
        assert session.awaiting_auto_resume is False
        assert session.overload_resume_count == 0
        await manager.close()


@pytest.mark.asyncio
async def test_non_overload_completion_ends_overload_chain(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-2", turn_seq=2)
    session.advance_overload_retry()
    session.advance_overload_retry()
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        await manager.handle_notification(_completed_turn(session))

        assert session.result_available is True
        assert session.status == "completed"
        assert session.overload_resume_count == 0
        assert session.overload_first_at is None
        await manager.close()


@pytest.mark.asyncio
async def test_kill_during_overload_wait_publishes_last_failure_without_new_turn(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1", turn_seq=1)
    session.availability_checked = True
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        await manager.handle_notification(_overloaded_turn(session))

        await manager.interrupt(session)

        assert session.result_available is True
        assert session.status == "failed"
        assert session.error["codexErrorInfo"] == "serverOverloaded"
        assert session.overload_resume_count == 0
        assert session.overload_resume_at is None
        assert session.turn_seq == 1
        await manager.close()


@pytest.mark.asyncio
async def test_send_message_during_overload_wait_delivers_instruction_as_reply(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1", turn_seq=1)
    session.availability_checked = True
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        await manager.handle_notification(_overloaded_turn(session))
        delivered: list[str] = []

        async def start_reply(_session: state.SessionState, prompt: str, **_kwargs: Any) -> tuple[str, dict[str, Any], None]:
            delivered.append(prompt)
            _session.turn_seq += 1
            return "reply_started", {}, None

        monkeypatch.setattr(manager, "_start_reply_locked", start_reply)

        result = await manager.send_message(session, "委譲元の指示")

        assert delivered == ["委譲元の指示"]
        assert result["delivery"] == "reply_started"
        assert result["previous_result"]["status"] == "failed"
        assert session.awaiting_auto_resume is False
        assert session.overload_resume_count == 0
        assert session.overload_resume_at is None
        await manager.close()


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [turn_state.OverloadWait, turn_state.UsageLimitWait])
async def test_child_result_is_kept_until_a_turn_is_accepted_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, wait: type[turn_state.ResultHold]
) -> None:
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="completed", label="調査")
    client = FakeCodexClient()
    monkeypatch.setattr(resume_waits, "OVERLOAD_RESUME_DELAYS_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(codex_usage_limit, "RECHECK_SECONDS", 0.0)
    monkeypatch.setattr(codex_reset, "should_wait", lambda *_args: True)
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        async with runner_manager.RunnerManager(agent, connection) as manager:
            backend: Any = manager._backend("codex")
            monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
            limit = codex_usage_limit.UsageLimitState(None, "five_hour") if wait is turn_state.UsageLimitWait else None
            session = await backend.start("調査", str(tmp_path))
            session.availability_checked = True
            session.record_child_activity("a2-child")
            with monkeypatch.context() as failing:
                failing.setattr(backend, "_read_usage_limit_failure", AsyncMock(return_value=limit))
                for turn_seq in (1, 2):
                    await backend._handle_notification(_overloaded_turn(session))
                    assert (type(session.hold), session.turn_seq) == (wait, turn_seq)
                    await manager._process_auto_resume()
            assert agents_db.pending_reports(connection, ["a2-child"])
            session.agent_message = "待機中: a2-child"
            await backend._handle_notification(_completed_turn(session))
            assert (type(session.hold), session.overload_resume_count) == (turn_state.BackgroundWait, 0)
            await manager._process_auto_resume()
            assert not agents_db.pending_reports(connection, ["a2-child"])
    prompts = [str(params["input"]) for method, params in client.requests if method == "turn/start"]
    assert [prompt.count(wait_summary.body_block("a2-child", "結果").strip().splitlines()[0]) for prompt in prompts] == [
        0,
        0,
        0,
        1,
    ]


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
@pytest.mark.asyncio
async def test_children_ending_apart_are_each_delivered_once_across_overloads(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-first", "a2-parent", status="completed", label="調査")
    add_child("a2-second", "a2-parent", status="running", label="調査")
    client = FakeCodexClient()
    monkeypatch.setattr(resume_waits, "OVERLOAD_RESUME_DELAYS_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(resume_waits, "CHILD_RESULT_GRACE_SECONDS", 0.0)
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        async with runner_manager.RunnerManager(agent, connection) as manager:
            backend: Any = manager._backend("codex")
            monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
            session = await backend.start("調査", str(tmp_path))
            session.availability_checked = True
            session.record_child_activity("a2-first")
            session.record_child_activity("a2-second")

            async def end_turn(message: dict[str, Any]) -> None:
                turn_seq = session.turn_seq
                await backend._handle_notification(message)
                await manager._process_auto_resume()
                assert session.turn_seq == turn_seq + 1

            await end_turn(_overloaded_turn(session))
            session.agent_message = "待機中: a2-first, a2-second"
            await end_turn(_completed_turn(session))
            assert session.read_children().working == {"a2-second"}
            await end_turn(_overloaded_turn(session))
            row = {"turn_seq": 1, "status": "completed", "finalized_at": "t"}
            agents_db.answer(connection, agents_db.opening_request(connection, "a2-second") or 0, {})
            agents_db.finish_turn(connection, "a2-second", turn_seq=1, row=row, result={**row, "agent_message": "結果2"})
            await end_turn(_overloaded_turn(session))
            session.agent_message = "待機中: a2-second"
            await end_turn(_completed_turn(session))
            assert not agents_db.pending_reports(connection, ["a2-first", "a2-second"])
    prompts = [str(params["input"]) for method, params in client.requests if method == "turn/start"]
    delivered = [
        [child in line for child in ("a2-first", "a2-second")]
        for prompt in prompts
        for line in [prompt.partition(wait_summary.WAIT_BODY_START_PREFIX)[2]]
    ]
    assert delivered == [[False, False], [False, False], [True, False], [False, False], [False, False], [False, True]]


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refused_by", "error"),
    [
        ("turn/start", "usageLimitExceeded"),
        ("turn/completed", "usageLimitExceeded"),
        ("turn/completed", "serverOverloaded"),
        ("turn/completed", "rateLimitExceeded"),
        ("turn/completed", "other"),
    ],
)
async def test_a_refused_successor_with_children_moves_to_the_next_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, refused_by: str, error: str
) -> None:
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="running", label="調査")
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda _model_type, **_options: candidates)
    monkeypatch.setattr(codex_reset, "should_wait", lambda *_args: False)
    monkeypatch.setattr(codex_auto_reset, "enabled", lambda: True)
    monkeypatch.setattr(codex_auto_reset, "resettable", lambda _limit: True)
    client = FakeCodexClient()
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        async with runner_manager.RunnerManager(agent, connection) as manager:
            backend = _InspectableAppServerManager(manager.sessions, manager._condition)
            monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
            monkeypatch.setattr(backend, "_reset_before_reply", AsyncMock())
            successor = FakeBackend(manager.sessions, "claude")
            install_backend(manager, "codex", backend)
            install_backend(manager, "claude", successor)
            start_turn = backend._start_turn

            async def refuse(session: state.SessionState, *args: Any, **options: Any) -> Any:
                manager.track_children(session)
                if refused_by == "turn/start":
                    raise codex.JsonRpcResponseError(refused_by, -32600, "上限", {"codexErrorInfo": error})
                started = await start_turn(session, *args, **options)
                refusal = _overloaded_turn(session, error)
                if error == "other":
                    refusal["params"]["turn"]["error"]["message"] = json.dumps({"error": {"param": "model"}})
                await backend.handle_notification(refusal)
                return started

            monkeypatch.setattr(backend, "_start_turn", refuse)
            response = await manager.start("plan", "残りの工程", str(tmp_path))
    assert (response["engine"], successor.prompts != []) == ("claude", True), "断られた後任を起動したと返した"
