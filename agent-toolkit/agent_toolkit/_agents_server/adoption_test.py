from __future__ import annotations

import asyncio
import json
import pathlib
import time
import types
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    adoption,
    agent_operations,
    commands,
    manager_types,
    peer_sessions,
    runner_client,
    runner_requests,
    session_handoff,
)
from agent_toolkit._atk.managed_temp import finished_sessions
from agent_toolkit._common import agents_db, effort, session_registry
from agent_toolkit._testing import agent_calls, legacy_service_requests
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _finish, _service, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


async def _legacy(manager: Any, cwd: pathlib.Path) -> str:
    started: manager_types.Started = await manager.start(HAIKU, _REQUEST, str(cwd), launch_kind="delegate", label="前の側")
    session = manager.sessions[started["session_id"]]
    session.touch()
    return started["session_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["send", "handoff"])
async def test_ended_conversation_continues_on_the_new_side(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    async with _service(tmp_path) as (manager, writer, backend), conversation(tmp_path, monkeypatch) as asker:
        install_backend(manager, "claude", backend)
        previous = await _legacy(manager, caller)
        assert await runner_client.adopt(asker, previous) is None, "動作中の担当を取り込んだ"
        await _finish(manager, writer, previous, "状態: completed\n結果: 前の成果")
        assert await runner_client.adopt(asker, previous) is None, "受け取っていない結果がある担当を取り込んだ"
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "前の成果" in out
        polling = asyncio.create_task(legacy_service_requests.answer_releases(writer, tmp_path))
        try:
            agent_id = await runner_client.adopt(asker, previous)
        finally:
            polling.cancel()
        assert agent_id is not None and agents_db.seat(previous) == agent_id
        assert adoption.adopt(previous) == agent_id, "同じ会話を2回取り込んだ"
        assert session_registry.handoff_successor(previous) == agent_id, "前のバージョンが同じ会話を再開できる"
        assert (await agent_calls.show(agent_id))["label"] == "前の側"

        if operation == "send":
            reply = await agent_operations.send_message(agent_id, "続きの指示")
            assert (reply["delivery"], reply["session_id"]) == ("reply_started", agent_id)
        else:
            assert (await agent_operations.start(handoff_from=agent_id, model_type=HAIKU, model_override="user_instruction"))[
                "session_id"
            ] == agent_id
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼1件" in out, out
    records = peer_sessions.launch_records()
    assert records[previous]["prompt"] == _REQUEST
    assert (previous in {key for key, value in records.items() if value["handoff_successor"]}) is (operation == "handoff")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["handoff", "orchestrator"])
async def test_conversation_kept_by_the_current_side_is_not_adopted(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    async with _service(tmp_path) as (manager, writer, backend), conversation(tmp_path, monkeypatch) as asker:
        install_backend(manager, "claude", backend)
        previous = await _legacy(manager, caller)
        if reason == "orchestrator":
            manager.sessions[previous].model_type = "orchestrate"
        await _finish(manager, writer, previous, "状態: completed\n結果: 前の成果")
        await writer.release(previous)
        monkeypatch.setattr(adoption.registry_index, "pending_session_ids", lambda _root: set())
        if reason == "handoff":
            assert session_registry.claim_handoff(previous) == ("claimed", None)
        assert not adoption.ready(previous)
        monkeypatch.setattr(adoption, "ready", lambda *_arguments: reason == "handoff")
        assert await runner_client.adopt(asker, previous) is None
        assert agents_db.rows() == [] and place.prompts == []
        if reason == "handoff":
            session_registry.finish_handoff(previous, None)
            agent_id = await runner_client.adopt(asker, previous)
            assert session_registry.handoff_successor(previous) == agent_id is not None
            assert session_registry.claim_handoff(previous) == ("started", agent_id)


@pytest.mark.asyncio
async def test_agent_keeps_its_work_while_and_after_it_is_taken_over(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed: list[tuple[str, bool]] = []
    area = tmp_path / "area"

    def observe(session_id: str) -> tuple[str, bool]:
        finished, by_registry = finished_sessions.session_finished(area, dict, lambda: {area: session_id})
        assert by_registry
        resolution = session_registry.resolve_conversation(session_id)
        stopped = resolution.phase is session_registry.Phase.STOPPED
        return "stopped" if stopped else resolution.state.value, finished

    save = agents_db.adopt

    def adopt(*arguments: Any, **options: Any) -> str:
        observed.append(observe(arguments[1]))
        assert session_registry.resolve(arguments[1]).phase is session_registry.Phase.STOPPED
        return save(*arguments, **options)

    monkeypatch.setattr(agents_db, "adopt", adopt)
    async with _service(tmp_path) as (manager, writer, backend), conversation(tmp_path, monkeypatch) as asker:
        install_backend(manager, "claude", backend)
        previous = await _legacy(manager, caller)
        await _finish(manager, writer, previous, "状態: completed\n結果: 前の成果")
        monkeypatch.setattr(adoption.registry_index, "pending_session_ids", lambda _root: set())
        observed.append(observe(previous))
        polling = asyncio.create_task(legacy_service_requests.answer_releases(writer, tmp_path))
        try:
            agent_id = await runner_client.adopt(asker, previous)
        finally:
            polling.cancel()
        assert agent_id is not None
        observed.append(observe(previous))
        assert observed == [("terminal", True)] * 3, "取り込みの前、手放した後、取り込んだ後で判定が変わった"
        await agent_operations.send_message(agent_id, "続きの指示")
        await until(lambda: len(place.prompts) == 1)
        assert observe(previous) == ("running", False)
        place.release.set()
        await ended(agent_id)
        assert observe(previous) == ("terminal", True)
        await runner_client.stop(agent_id)
        await until(lambda: observe(previous) == ("stopped", True))


@pytest.mark.asyncio
async def test_a_failed_takeover_leaves_no_reservation(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _service(tmp_path) as (manager, writer, backend), conversation(tmp_path, monkeypatch) as asker:
        install_backend(manager, "claude", backend)
        previous = await _legacy(manager, caller)
        await _finish(manager, writer, previous, "状態: completed\n結果: 前の成果")
        await writer.release(previous)
        monkeypatch.setattr(adoption.registry_index, "pending_session_ids", lambda _root: set())

        def fail(*_arguments: Any, **_options: Any) -> str:
            raise OSError("書けない")

        with monkeypatch.context() as patched:
            patched.setattr(agents_db, "adopt", fail)
            with pytest.raises(OSError, match="書けない"):
                await runner_client.adopt(asker, previous)
        assert session_registry.resolve_conversation(previous).phase is session_registry.Phase.STOPPED and place.prompts == []
        assert await runner_client.adopt(asker, previous) is not None


@pytest.mark.asyncio
async def test_adopted_agent_resumes_after_its_process_stops(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _service(tmp_path) as (manager, writer, backend), conversation(tmp_path, monkeypatch) as asker:
        install_backend(manager, "claude", backend)
        previous = await _legacy(manager, caller)
        await _finish(manager, writer, previous, "状態: completed\n結果: 前の成果")
        await writer.release(previous)
        monkeypatch.setattr(adoption.registry_index, "pending_session_ids", lambda _root: set())
        agent_id = await runner_client.adopt(asker, previous)
        assert agent_id is not None
        await agent_operations.send_message(agent_id, "続きの指示")
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        monkeypatch.setattr("agent_toolkit._agents_server.conversation_inputs.recorded", lambda *_arguments: True)
        place.release.set()
        place.ensure()
        await until(lambda: (agents_db.read(agent_id) or {})["status"] == "completed")
    assert len(place.prompts) == 2 and "続きから再開" in place.prompts[1]


@pytest.mark.asyncio
async def test_effort_changes_for_the_agent_and_its_launcher_only(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(effort, "cli_levels", lambda *_arguments: ("low", "medium", "high"))
    applied: list[str] = []

    async def set_effort(_self: Any, _session: Any, value: str) -> None:
        applied.append(value)

    monkeypatch.setattr("agent_toolkit._testing.runner_support.Engine.set_effort", set_effort, raising=False)
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        own = {agents_db.AGENT_ENV: agent_id}
        assert runner_client.effort_target(None, own) == agent_id
        with pytest.raises(ValueError, match="直接の親"):
            await runner_client.change_effort(agent_id, "up", {agents_db.AGENT_ENV: "a2-other"})
        launcher = {"CLAUDE_CODE_SESSION_ID": "root-session"}
        abandoned = tmp_path / "abandoned"
        abandoned.touch()
        with agents_db.connect() as connection:
            orphan = agents_db.post(
                connection, agent_id, "effort", {"direction": "up", "actor": agent_id, "deadline_file": str(abandoned)}
            )
            assert orphan is not None
        post = agents_db.post
        clock = types.SimpleNamespace(time=lambda: time.time() - 31, monotonic=time.monotonic)

        def delayed_post(*args: Any, **kwargs: Any) -> int | None:
            message_id = post(*args, **kwargs)
            clock.time = time.time
            return message_id

        with monkeypatch.context() as patch:
            patch.setattr(runner_client, "time", clock)
            patch.setattr(agents_db, "post", delayed_post)
            running = await runner_client.change_effort(agent_id, "up", launcher)
        with agents_db.connect() as connection:
            refusal = json.loads(agents_db.message(connection, orphan)["response"])
            assert "待つ時間が過ぎた" in refusal["error"]["message"]
        assert (running["previous_effort"], running["effort"], running["auto_resume"]) == ("low", "medium", False)
        with monkeypatch.context() as patch:
            late = types.SimpleNamespace(time=lambda: time.time() + 31, monotonic=time.monotonic)
            patch.setattr(runner_requests, "time", late)
            refused = await runner_client.change_effort(agent_id, "up", launcher)
            assert "待つ時間が過ぎた" in refused["error"]
        assert applied == ["medium"]
        assert (await runner_client.change_effort(agent_id, "up", own))["auto_resume"] is True
        place.release.set()
        await ended(agent_id)
        assert len(place.prompts) == 2
        done = await runner_client.change_effort(agent_id, "down", launcher)
        assert (done["previous_effort"], done["effort"]) == ("high", "medium")
        await ended(agent_id)
        assert (await agent_calls.show(agent_id))["effort"] == "medium"
        await agent_operations.send_message(agent_id, "続ける")
        await ended(agent_id)
        assert (await agent_calls.show(agent_id))["effort"] == "medium"


def test_show_accepts_the_previous_identifier(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    with agents_db.connect() as connection:
        agent_id = agents_db.adopt(
            connection,
            "old-conversation",
            caller={},
            resume={},
            row={"turn_seq": 1, "status": "completed", "label": "前の側"},
            owner_root="root-session",
            owner_writer="root.json",
            cwd="/",
            plugin_root="/",
        )
    from agent_toolkit import atk

    with pytest.raises(SystemExit) as exit_:
        atk.main(["agents", "show", "old-conversation"])
    assert exit_.value.code == 0, commands
    assert json.loads(capsys.readouterr().out)["session_id"] == agent_id
