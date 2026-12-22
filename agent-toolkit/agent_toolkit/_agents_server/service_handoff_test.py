from __future__ import annotations

import asyncio
import datetime
import json
import os
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    cli_turn,
    launch_requests,
    mcp_tools,
    service_rpc,
    service_transport,
    service_types,
    session_errors,
    shared_roots,
    state,
    status_file,
    turn_state,
)
from agent_toolkit._agents_server.codex_start import CodexQuotaUnavailable
from agent_toolkit._agents_server.codex_types import CurrentQuotaOrigin
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._agents_server.service_session_move import _restore_caller
from agent_toolkit._atk import config
from agent_toolkit._common import runtime_environment, session_registry
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    _complete,
    _manager_with_fake,
    install_backend,
)


def _public_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    target = {
        "generation": "current",
        "server_instance": "isolated",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
    return service


def _caller(tmp_path: Path, identifier: str) -> runtime_environment.CallerContext:
    return runtime_environment.CallerContext(
        {"CODEX_THREAD_ID": identifier, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, tmp_path
    )


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "new_assignment", "age", "reason"),
    [
        ("same", False, 120, None),
        ("new", True, 120, "new_assignment"),
        ("new", True, 360, "cache_elapsed_or_unknown"),
        ("recovered", False, 120, "preferred_recovered"),
        ("unobserved", False, 120, None),
        ("different_worktree", False, 120, None),
        ("running", False, 120, None),
        ("explicit", False, 120, None),
    ],
)
async def test_public_continuation_routes_a_new_assignment_or_recovered_preference(
    tmp_path, monkeypatch, case, new_assignment, age, reason
):
    first = ("claude", "first", "high")
    second = ("claude", "second", "medium")
    candidates: list[state.ModelCandidate] = [second]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    service = _public_service(tmp_path, monkeypatch)
    async with _manager_with_fake("claude") as (manager, backend):
        caller = _caller(tmp_path, "parent")
        service.managers.conversations["parent"] = Conversation(manager, caller)

        async def call(name, **arguments):
            with runtime_environment.bind(caller):
                return await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))

        handoff = tmp_path / "handoff.md"
        handoff.write_text("検証済みの成果と残る作業", encoding="utf-8")
        initial = await call("start", mode="explore", prompt=f"元の作業\n引き継ぎ記録先: {handoff}", cwd=str(tmp_path))
        assert not initial.is_error
        predecessor = initial.structured_content["session_id"]
        assert initial.structured_content["launch_preference"]["reason"] == "preferred"
        old = manager.sessions[predecessor]
        now = datetime.datetime.now(datetime.UTC)
        if case != "running":
            _complete(old, message="前回の結果")
            old.last_model_response_at = (now - datetime.timedelta(seconds=age)).isoformat()
        if case == "explicit":
            old.explicit_role_model = True
        if case not in {"same", "new"}:
            candidates[:] = [first, second]
        if case not in {"same", "new", "unobserved"}:
            peer = state.SessionState(
                "peer",
                str(tmp_path / "other") if case == "different_worktree" else str(tmp_path),
                engine=first[0],
                model=first[1],
                effort=first[2],
                model_type=old.model_type,
                launch_kind=old.launch_kind,
                last_model_response_at=now.isoformat(),
            )
            peer.model_output_observed = True
            manager.sessions[peer.session_id] = peer

        status = await call("send_message", session_id=predecessor, prompt="次の指示", new_assignment=new_assignment)
        assert not status.is_error
        reply = status.structured_content
        if reason is None:
            assert reply["delivery"] == ("steered" if case == "running" else "reply_started")
            assert backend.send_calls == len(backend.start_calls) == 1
            return

        assert reply["delivery"] == "reply_handoff_required"
        assert reply["handoff_reason"] == reason
        assert backend.send_calls == 0
        assert old.result_available and not old.result_delivered and not old.followup_prompts
        started = await call("start", handoff_from=reply["handoff_from"], handoff_record_only=reply["handoff_record_only"])
        assert not started.is_error
        successor = started.structured_content["session_id"]
        assert successor != predecessor
        expected = first if case == "recovered" else second
        actual = started.structured_content["launch_identity"]
        assert (actual["engine"], actual["model"], actual["effort"]) == expected
        assert "次の指示" not in backend.prompts[-1]
        assert (await call("start", handoff_from=predecessor, handoff_record_only=True)).is_error
        assert (await call("send_message", session_id=predecessor, prompt="次の指示")).is_error
        assert backend.send_calls == 0 and len(backend.start_calls) == 2
        sent = await call("send_message", session_id=successor, prompt="次の指示")
        assert not sent.is_error and backend.send_calls == 1


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["preflight", "candidate-resolution", "excluded", "initialization", "cli", "transport"])
async def test_handoff_retries_only_a_confirmed_start_failure(tmp_path, monkeypatch, stage):
    confirmed_failure = stage != "transport"
    service = _public_service(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "first", "high")])
    async with _manager_with_fake("claude") as (manager, backend):
        caller = _caller(tmp_path, "parent")
        service.managers.conversations["parent"] = Conversation(manager, caller)

        async def call(name, **arguments):
            with runtime_environment.bind(caller):
                return await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))

        handoff = tmp_path / "handoff.md"
        handoff.write_text("検証済みの成果と残る作業", encoding="utf-8")
        initial = await call("start", mode="explore", prompt=f"作業\n引き継ぎ記録先: {handoff}", cwd=str(tmp_path))
        assert not initial.is_error
        predecessor = initial.structured_content["session_id"]
        _complete(manager.sessions[predecessor])
        state_root = service.directory.parent.parent
        session_registry.publish(
            predecessor, state=session_registry.PublicationState.RESULT_COMPLETED, turn_seq=1, state_root=state_root
        )
        resolve = manager._resolve_start_candidates

        async def exclude_all(*args, **kwargs):
            candidates, _, preferred = await resolve(*args, **kwargs)
            return candidates, {candidate: "利用不可" for candidate in candidates}, preferred

        with monkeypatch.context() as unavailable:
            if stage == "preflight":
                unavailable.setattr(launch_requests, "check_plugin_commands", AsyncMock(side_effect=OSError("uv --version")))
            elif stage == "candidate-resolution":
                unavailable.setattr(manager, "_resolve_start_candidates", AsyncMock(side_effect=ValueError("候補解決失敗")))
            elif stage == "excluded":
                unavailable.setattr(manager, "_resolve_start_candidates", exclude_all)
            elif stage == "initialization":
                uncreated = session_errors.SessionInitializationTimeoutError("初期化が時間切れ")
                uncreated.uncreated = True
                unavailable.setattr(backend, "start", AsyncMock(side_effect=uncreated))
            elif stage == "cli":
                cli = FakeBackend(manager.sessions, "agy")
                error = cli_turn.CliTurnManager._not_created("Antigravity CLI ended before the init event: stderr=")
                unavailable.setattr(cli, "start", AsyncMock(side_effect=error))
                install_backend(manager, "agy", cli)
                unavailable.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("agy", "g", "high")])
            else:
                unavailable.setattr(manager, "_start_until_initialized", AsyncMock(side_effect=OSError("応答を喪失")))
            failed = await call("start", handoff_from=predecessor, handoff_record_only=True)
        assert failed.is_error and backend.send_calls == 0 and len(backend.start_calls) == 1
        shown = await call("show", session_id=predecessor)
        request_id = shown.structured_content["handoff_request_id"]
        observed = await call("start_status", request_id=request_id)
        assert observed.structured_content["request_status"] == ("failed" if confirmed_failure else "unknown")
        if stage == "excluded":
            assert observed.structured_content["diagnostics"] == [
                "後任を起動できませんでした",
                "claude:first/high: 利用不可",
            ]
        assert "handoff_candidate" not in observed.structured_content
        reg_file = session_registry.registry_directory(state_root) / f"{predecessor}.json"
        assert "handoff_successor" not in json.loads(reg_file.read_text(encoding="utf-8"))
        duplicate = await call("start", handoff_from=predecessor, handoff_record_only=True)
        assert duplicate.is_error and "別の要求が起動中です" not in str(duplicate.content)
        retry = {"handoff_from": predecessor, "handoff_record_only": True, "handoff_retry_failed": request_id}
        started = await call("start", **retry)
        assert started.is_error is not confirmed_failure
        if not confirmed_failure:
            assert "別の要求が起動中です" not in str(started.content)
        assert (await call("start", **retry)).is_error
        assert len(backend.start_calls) == 1 + int(confirmed_failure)
        registered = session_registry.handoff_successor(predecessor, state_root=state_root)
        assert registered == (started.structured_content["session_id"] if confirmed_failure else None)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["recovered", "overloaded", "waiting"])
async def test_recovered_preference_with_expired_cache_transfers_one_instruction_and_child_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    service = _public_service(tmp_path, monkeypatch)
    first: tuple[Literal["codex"], str, str] = ("codex", "first", "high")
    second: tuple[Literal["claude"], str, str] = ("claude", "second", "medium")
    candidates: list[state.ModelCandidate] = [first, second]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: candidates)

    def conversation(identifier: str, engine: Literal["claude", "codex"]) -> tuple[Conversation, FakeBackend]:
        writer = status_file.StatusFileWriter(
            {}, shared_roots.StatusFileIdentity("shared-root", f"{identifier}.json", identifier), state_root=tmp_path
        )
        manager = AgentsServerManager(writer)
        backend = FakeBackend(manager.sessions, engine)
        install_backend(manager, engine, backend)
        caller = runtime_environment.CallerContext(
            {"CODEX_THREAD_ID": identifier, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, tmp_path
        )
        item = Conversation(manager, caller)
        service.managers.conversations[identifier] = item
        return item, backend

    async def call(item: Conversation, name: str, **arguments: Any) -> CallToolResult:
        with runtime_environment.bind(item.caller):
            result = await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))
        assert isinstance(result, CallToolResult)
        return result

    try:
        parent, backend = conversation("parent", "claude")
        codex = FakeBackend(parent.manager.sessions, "codex")
        install_backend(parent.manager, "codex", codex)
        codex_start = codex.start
        claude_start = backend.start
        quota: CurrentQuotaOrigin = {
            "provider": "openai",
            "limit_type": "five_hour",
            "account": "scope",
            "contract": "subscription",
            "weekly_id": "weekly",
            "observed_at": 100.0,
            "resets_at": 300.0,
        }
        recovered = AsyncMock(return_value=True)
        monkeypatch.setattr(codex, "recovered_quota", recovered, raising=False)

        async def exhausted(*_args: Any, **_kwargs: Any) -> state.SessionState:
            codex.start_calls.append((first[1], first[2], "explore"))
            raise CodexQuotaUnavailable("usageLimitExceeded", "利用枠の回復を待つ", quota)

        async def wait_for_reset(*args: Any, **kwargs: Any) -> state.SessionState:
            session = await claude_start(*args, **kwargs)
            session.hold_result(turn_state.UsageLimitWait({"status": "running"}, asyncio.get_running_loop().time() + 300))
            session.record_api_error("usage_limit", None)
            return session

        monkeypatch.setattr(codex, "start", exhausted)
        handoff = tmp_path / "handoff.md"
        handoff.write_text("検証済みの成果と残る作業", encoding="utf-8")
        initial = await call(parent, "start", mode="explore", prompt=f"作業\n引き継ぎ記録先: {handoff}", cwd=str(tmp_path))
        assert not initial.is_error and initial.structured_content is not None
        predecessor = initial.structured_content["session_id"]
        original = parent.manager.sessions[predecessor]
        assert original.launch_preference is not None and original.launch_preference["reason"] == "usage_limit"
        assert original.preferred_codex_quota == quota
        monkeypatch.setattr(codex, "start", codex_start)

        source, _ = conversation(predecessor, "codex")
        candidates[:] = [("codex", "child", "high")]
        started_child = await call(source, "start", mode="explore", prompt="子の作業", cwd=str(tmp_path))
        assert not started_child.is_error and started_child.structured_content is not None
        child = source.manager.sessions[started_child.structured_content["session_id"]]
        _complete(child, message="子の結果")

        _complete(original, message="前任の既済みの応答")
        now = datetime.datetime.now(datetime.UTC)
        original.last_model_response_at = (now - datetime.timedelta(minutes=10)).isoformat()
        candidates[:] = [first, second]
        prompt = "残工程を進める"
        request = await call(parent, "send_message", session_id=predecessor, prompt=prompt, new_assignment=True)
        assert not request.is_error and request.structured_content is not None
        assert request.structured_content["delivery"] == "reply_handoff_required" and backend.send_calls == 0
        assert request.structured_content["handoff_reason"] == "preferred_recovered"
        recovered.assert_awaited_once_with(quota, str(tmp_path), original.launch_kind, original.model_type)

        resolve = parent.manager._resolve_start_candidates

        async def resolve_after_recovery(*args: Any, **kwargs: Any):
            available, excluded, preferred = await resolve(*args, **kwargs)
            return available, {**excluded, first: "serverOverloaded"}, preferred

        with monkeypatch.context() as race:
            if outcome == "overloaded":
                race.setattr(parent.manager, "_resolve_start_candidates", resolve_after_recovery)
            if outcome == "waiting":
                race.setattr(codex, "start", exhausted)
                race.setattr(backend, "start", wait_for_reset)
            successor = await call(parent, "start", handoff_from=predecessor, handoff_record_only=True)
        assert not successor.is_error and successor.structured_content is not None
        actual = successor.structured_content["launch_identity"]
        identifier = successor.structured_content["session_id"]
        assert identifier != predecessor
        chosen = first if outcome == "recovered" else second
        successor_backend = codex if outcome == "recovered" else backend
        assert (actual["engine"], actual["model"], actual["effort"]) == chosen
        launch_prompt = successor_backend.prompts[-1]
        assert str(handoff) in launch_prompt and prompt not in launch_prompt
        assert "前任の既済みの応答" not in launch_prompt
        assert (await call(parent, "send_message", session_id=predecessor, prompt=prompt)).is_error
        assert backend.send_calls == codex.send_calls == 0
        replacement = parent.manager.sessions[identifier]
        if outcome == "waiting":
            assert codex.start_calls == [(first[1], first[2], "explore")] * 2
            assert replacement.launch_preference is not None and replacement.launch_preference["reason"] == "usage_limit"
            shown = await call(parent, "show", session_id=identifier)
            assert shown.structured_content is not None and shown.structured_content["api_error"]["type"] == "usage_limit"
            assert shown.structured_content["result_held"] is True
            before = await call(parent, "show", session_id=predecessor)
            assert before.structured_content is not None and before.structured_content["handoff_successor"] == identifier
            assert replacement.followup_prompts == () and backend.send_calls == codex.send_calls == 0
            replacement.clear_hold()
            replacement.api_error = None
            ready = await call(parent, "show", session_id=identifier)
            assert ready.structured_content is not None and "api_error" not in ready.structured_content
        delivered = await call(parent, "send_message", session_id=identifier, prompt=prompt)
        assert not delivered.is_error and successor_backend.send_calls == 1
        assert backend.send_calls + codex.send_calls == 1
        assert original.result_available and not original.result_delivered
        assert replacement.followup_prompts == (prompt,)
        receiving, _ = conversation(identifier, chosen[0])
        collected = await call(receiving, "collect_handoff", timeout=0)
        assert not collected.is_error and collected.structured_content is not None
        assert collected.structured_content["agent_message"] == "子の結果"
        assert (await call(receiving, "collect_handoff", timeout=0)).structured_content == {
            "session_id": child.session_id,
            "status": "expired",
        }
        _complete(replacement, message="残工程を終えた")
        found = await parent.manager.wait(inherited_targets={identifier})
        assert found["agent_message"] == "残工程を終えた"
    finally:
        for item in service.managers.conversations.values():
            item.manager.sessions.clear()
            await item.manager.close()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("via_owner", [False, True])
@pytest.mark.parametrize("start_confirmed", [False, True])
async def test_lost_handoff_response_does_not_start_second_successor(tmp_path, monkeypatch, start_confirmed, via_owner):
    service = _public_service(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "first", "high")])
    async with _manager_with_fake("claude") as (manager, backend), _manager_with_fake("claude") as (next_manager, _):
        caller = _caller(tmp_path, "parent")
        origin = Conversation(manager, caller)
        service.managers.conversations["parent"] = origin

        async def call(name, **arguments):
            with runtime_environment.bind(caller):
                return await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))

        handoff = tmp_path / "handoff.md"
        handoff.write_text("残工程", encoding="utf-8")
        result = await call("start", mode="explore", prompt=f"task\n引き継ぎ記録先: {handoff}", cwd=str(tmp_path))
        assert not result.is_error
        predecessor = result.structured_content["session_id"]
        _complete(manager.sessions[predecessor])
        start_handoff = manager.start_handoff
        await_start_outcome = manager._await_start_outcome
        successors = []

        async def lose_response(*args, **kwargs):
            response = await start_handoff(*args, **kwargs)
            successors.append(response["session_id"])
            raise OSError("後任開始後、応答を喪失")

        async def lose_start_confirmation(session):
            await await_start_outcome(session)
            successors.append(session.session_id)
            raise OSError("後任初期化後、応答を喪失")

        with monkeypatch.context() as fault:
            if start_confirmed:
                fault.setattr(manager, "start_handoff", lose_response)
            else:
                fault.setattr(manager, "_await_start_outcome", lose_start_confirmation)
            dropped = await call("start", handoff_from=predecessor, handoff_record_only=True)
            assert dropped.is_error
            assert any("応答を喪失" in item.text for item in dropped.content if item.type == "text")
        assert len(successors) == 1
        successor = successors[0]
        shown = await call("show", session_id=predecessor)
        request_id = shown.structured_content["handoff_request_id"]
        reconnected = _coordinator(service.directory, {**service.target, "generation": "next"})
        reconnected.managers.conversations["parent"] = Conversation(next_manager, caller)
        monkeypatch.setattr(reconnected, "_current", lambda: reconnected.target)
        query = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
        with runtime_environment.bind(caller):
            received = await reconnected.call_tool(None, query)
        other = runtime_environment.CallerContext({"CODEX_THREAD_ID": "other", "HOME": str(tmp_path)}, tmp_path)
        with runtime_environment.bind(other):
            hidden = await reconnected.call_tool(None, query)
        assert hidden.structured_content == {"request_id": request_id, "request_status": "not_found"}
        if start_confirmed:
            assert shown.structured_content["handoff_successor"] == successor
            assert "handoff_candidate" not in shown.structured_content
            assert received.structured_content["request_status"] == "started"
            assert received.structured_content["session_id"] == successor
        else:
            assert shown.structured_content["handoff_candidate"] == successor
            assert "handoff_successor" not in shown.structured_content
            assert received.structured_content["request_status"] == "unknown"
            assert received.structured_content["handoff_candidate"] == successor
        retry = await call("start", handoff_from=predecessor, handoff_record_only=True)
        assert retry.is_error
        assert len(backend.start_calls) == 2

        async def rpc(_target, operation, arguments, **_kwargs):
            assert operation == "owned_call"
            return await service.owned_call(
                arguments["parent"],
                _restore_caller(arguments["caller"]),
                CallToolRequestParams.model_validate(arguments["params"]),
            )

        async def send(identifier):
            if not via_owner:
                return await call("send_message", session_id=identifier, prompt="新しい指示")
            with runtime_environment.bind(caller):
                return await reconnected.call_tool(
                    None,
                    CallToolRequestParams(name="send_message", arguments={"session_id": identifier, "prompt": "新しい指示"}),
                )

        if via_owner:
            monkeypatch.setattr(service_rpc, "request", rpc)
            monkeypatch.setattr(reconnected, "_owner", AsyncMock(return_value=service.target))
            monkeypatch.setattr(reconnected, "_owns", AsyncMock(side_effect=lambda _, parent, sid: service.owns(parent, sid)))
        reply = await send(predecessor)
        assert reply.is_error and backend.send_calls == 0
        with monkeypatch.context() as read_failure:
            read_failure.setattr(service.start_requests, "read_owned_handoff", AsyncMock(side_effect=OSError("照会先なし")))
            unavailable = await send(successor)
        assert unavailable.is_error and backend.send_calls == 0
        sent = await send(successor)
        assert sent.is_error is not start_confirmed
        assert backend.send_calls == int(start_confirmed)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_reconnected_service_checks_retained_candidate_before_delivery(tmp_path, monkeypatch):
    directory = tmp_path / "services" / "agents-server"
    target = {"generation": "next", "server_instance": "isolated", "process": service_transport.process_identity(os.getpid())}
    service = _coordinator(directory, target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(service, "_owner", AsyncMock(return_value=None))
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
    caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": "parent", "HOME": str(tmp_path)}, tmp_path)
    predecessor, candidate = "previous-session", "candidate-session"
    record = await service.start_requests.reserve_handoff("parent", predecessor, str(tmp_path))
    await service.start_requests.update_handoff(predecessor, {**record, "candidate": candidate, "state": "unknown"})
    session_registry.publish(
        candidate,
        state=session_registry.PublicationState.PENDING_RUNNING,
        cwd=str(tmp_path),
        engine="claude",
        launch_info=session_registry.LaunchInfo(handoff_predecessor=predecessor),
        launcher_session_id="parent",
        state_root=tmp_path,
    )
    async with _manager_with_fake("claude") as (manager, _):
        service.managers.conversations["parent"] = Conversation(manager, caller)
        send = AsyncMock(return_value={"delivery": "reply_started", "label": "test"})
        monkeypatch.setattr(manager, "send_message", send)
        params = CallToolRequestParams(name="send_message", arguments={"session_id": candidate, "prompt": "新しい指示"})
        with runtime_environment.bind(caller):
            assert (await service.call_tool(None, params)).is_error
            send.assert_not_awaited()
            await service.start_requests.update_handoff(predecessor, service_types.started(record, {"session_id": candidate}))
            assert not (await service.call_tool(None, params)).is_error
            send.assert_awaited_once()
