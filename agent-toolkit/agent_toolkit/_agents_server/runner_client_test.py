from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sqlite3
import threading
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    resume_waits,
    runner,
    runner_client,
    runner_manager,
    runner_requests,
    runner_wait,
    session_errors,
    session_handoff,
    state,
)
from agent_toolkit._atk import lane_records, lane_workers, managed_temp
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import (
    agents_db,
    agents_db_storage,
    delegated_session,
    delivery_class,
    message_format,
    runtime_environment,
    session_registry,
    task_documents,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import agent_calls
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import (
    HAIKU,
    Engine,
    Place,
    add_child,
    conversation,
    end_child,
    ended,
    start_explore,
    until,
)
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_start_followup_wait_and_stop(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU, label="調べ")
        agent_id = started["session_id"]
        assert agents_db.is_agent_id(agent_id) and started["root_session_id"] == "root-session"
        assert session_registry.resolve(agent_id).phase is session_registry.Phase.RUNNING
        assert [row["session_id"] for row in (await agent_calls.listing())["sessions"]] == [agent_id]
        assert (await agent_calls.show(agent_id))["label"] == "調べ"

        place.release.set()
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and agent_id in out and "依頼1件" in out, out
        request = message_format.delegation_delivery_body(place.prompts[0])
        assert request is not None and _REQUEST in request and "<!-- atk m" not in request, "起動の依頼として読めない"
        registered = session_registry.resolve(agent_id)
        assert registered.phase is session_registry.Phase.ENDED and registered.resume_info is not None
        assert registered.resume_info.launch_info.model_output_observed

        reply = await agent_operations.send_message(agent_id, "追加: 書き込み順も調べる", delivery_id="d1")
        assert reply["delivery"] == "reply_started", reply
        assert "previous_result" not in reply
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼2件" in out and "依頼1件" not in out, out
        assert (await agent_calls.show(agent_id, delivery_id="d1"))["delivery"]["mark"] == "accepted"

        assert await runner_client.stop(agent_id) == {}
        with pytest.raises(ActionableError, match="stopped"):
            await agent_operations.send_message(agent_id, "まだ続ける")
        assert [body.count('kind="plugin-resources"') for body in place.prompts] == [1, 0]
        assert (await agent_calls.listing(include_terminated=True))["sessions"] == []


@pytest.mark.asyncio
async def test_send_reads_agents_saved_by_a_version_with_more_fields(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agents = [(await start_explore(asker, caller))["session_id"] for _ in range(2)]
        for agent_id in agents:
            await ended(agent_id)
        with agents_db.connect() as connection:
            for agent_id in agents:
                saved = agents_db.agent(connection, agent_id)
                assert saved is not None
                resume = json.loads(saved["resume"])
                resume["fields"]["added_later"] = {"kind": "value", "value": 1}
                agents_db.update(connection, agent_id, resume=resume)
        assert (await agent_operations.send_message(agents[0], "続けて"))["delivery"] == "reply_started"
        await ended(agents[0])
    assert len(place.prompts) == 3


@pytest.mark.asyncio
async def test_kill_returns_to_the_caller_and_the_agent_can_continue(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = (await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        with pytest.raises(ActionableError, match="running turn"):
            await runner_client.stop(agent_id)
        assert (await agent_operations.kill(agent_id))["status"] == "interrupted"
        await ended(agent_id)
        assert runner_wait.targets("root-session", "root.json", None) == [], "中断した側へ返した結果をもう一度届ける"

        place.release.set()
        assert (await agent_operations.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        assert runner_wait.targets("root-session", "root.json", None) == [agent_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"stop": True}, {"force": True}])
async def test_agent_cannot_interrupt_itself_but_can_interrupt_its_child(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, bool]
) -> None:
    async with conversation(tmp_path, monkeypatch):
        own, child = [
            (await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
            for _ in range(2)
        ]
        monkeypatch.setenv(agents_db.AGENT_ENV, own)
        with runtime_environment.bind(runtime_environment.CallerContext(dict(os.environ), tmp_path)):
            with pytest.raises(ActionableError, match="担当自身") as refused:
                await agent_operations.kill(own, **options)
            assert "session_id" in str(refused.value.next_action)
            assert (await agent_calls.show(own))["status"] == "running"
            assert (await agent_operations.kill(child, **options))["status"] == "interrupted"
        place.release.set()
        await ended(own)
        assert (await agent_calls.show(own))["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "finalized", "child", "stop", "shown", "receipt"),
    [
        ("待機中: child", True, True, False, ("`atk agents show`", "`atk agents wait`で受け取り"), False),
        ("待機中: child", True, False, False, ("`atk agents show`",), False),
        ("最終結果", False, True, False, ("`atk agents wait`で受け取り",), True),
        ("最終結果", False, False, False, (), False),
        ("最終結果", False, True, True, (), False),
    ],
)
async def test_kill_guides_what_to_do_with_the_returned_result(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    finalized: bool,
    child: bool,
    stop: bool,
    shown: tuple[str, ...],
    receipt: bool,
) -> None:
    error = {"unobservedSessions": ["a2-received"]} | ({"heldResultFinalized": True} if finalized else {})
    result = {"status": "completed", "agent_message": message, "error": error}
    interrupt = runner_manager.RunnerManager.kill

    async def kill(self: runner_manager.RunnerManager, *arguments: Any, **options: Any) -> Any:
        await interrupt(self, *arguments, **options)
        return result

    monkeypatch.setattr(runner_manager.RunnerManager, "kill", kill)
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU, label="scope-review"
        )
        if child:
            add_child("a2-child", started["session_id"], status="running", label="調べ")
        answer = await agent_operations.kill(started["session_id"], stop=stop)
    action = answer.get("next_action", "")
    assert answer["agent_message"] == message
    assert all(text in action for text in shown) and bool(action) is bool(shown)
    assert ("調べ（a2-child、running）" in action) is (child and not stop)
    assert ("レビュー結果を受領しました" in action) is receipt
    assert ("read_requirements" in answer) is receipt
    if not stop:
        assert answer.get("error") == ({"heldResultFinalized": True} if finalized else None)
    assert len(place.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_kill_without_waiting_leaves_the_result_to_the_wait(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    monkeypatch.setattr(Engine, "interrupt", AsyncMock())
    async with conversation(tmp_path, monkeypatch):
        agent_id = (await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        assert (await agent_operations.kill(agent_id, timeout=0, stop=stop))["status"] == "running"
        place.release.set()
        await ended(agent_id)
    assert runner_wait.targets("root-session", "root.json", None) == [agent_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, 30])
async def test_kill_result_survives_a_runner_that_stops_before_the_end(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, timeout: int
) -> None:
    monkeypatch.setattr(Engine, "interrupt", AsyncMock())
    async with conversation(tmp_path, monkeypatch):
        agent_id = (await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        killing = asyncio.create_task(agent_operations.kill(agent_id, timeout=timeout))
        if timeout:
            with agents_db.connect() as connection:
                await until(lambda: any(row["kind"] == "interrupt" for row in agents_db.open_requests(connection, agent_id)))
        else:
            assert (await killing)["status"] == "running"
        place.crashes = True
        await ended(agent_id)
        place.crashes = False
        place.ensure()
        with agents_db.connect() as connection:
            await until(lambda: not agents_db.open_requests(connection, agent_id))
        await ended(agent_id)
        assert (await killing)["status"] == ("interrupted" if timeout else "running")
    with agents_db.connect() as connection:
        reports = [json.loads(row["body"])["status"] for row in agents_db.pending_reports(connection, [agent_id])]
    assert reports == ([] if timeout else ["interrupted"])


@pytest.mark.asyncio
async def test_agent_survives_a_long_write_of_another_process(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writing = threading.Event()
    run = runner.Runner.run
    timeouts: list[int] = []

    async def observe_writes(self: runner.Runner) -> None:
        def trace(sql: str) -> None:
            if place.release.is_set() and sql == "BEGIN IMMEDIATE":
                writing.set()

        timeouts.append(self.connection.execute("PRAGMA busy_timeout").fetchone()[0])
        self.connection.set_trace_callback(trace)
        await run(self)

    monkeypatch.setattr(runner.Runner, "run", observe_writes)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        with agents_db.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            place.release.set()
            assert await asyncio.to_thread(writing.wait, 15)
            with agents_db.connect() as contender, pytest.raises(sqlite3.OperationalError, match="database is locked"):
                contender.execute("PRAGMA busy_timeout=0")
                contender.execute("BEGIN IMMEDIATE")
            assert timeouts[0] > 1000
            writer.execute("ROLLBACK")
        await ended(agent_id)
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
    assert selected is not None and (selected["state"], selected["fail_count"]) == ("done", 0)
    assert len(place.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("freed", [True, False], ids=["freed", "stuck"])
async def test_request_waits_for_the_write_turn_or_says_it_was_not_saved(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, freed: bool
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        place.release.set()
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        if not freed:
            monkeypatch.setattr(agents_db_storage, "WRITE_WAIT_SECONDS", 0.05)
        arrived = threading.Semaphore(0)
        limits: list[float] = []
        connect = agents_db_storage.sqlite3.connect

        def observed(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            connection = connect(*args, **kwargs)
            limits.append(kwargs["timeout"])
            connection.set_trace_callback(lambda sql: arrived.release() if sql == "BEGIN IMMEDIATE" else None)
            return connection

        failures: list[Any] = []
        with agents_db.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            monkeypatch.setattr(agents_db_storage.sqlite3, "connect", observed)
            requests = [
                asyncio.create_task(start_explore(asker, caller)),
                asyncio.create_task(runner_client.call("send_message", {"session_id": agent_id, "prompt": "追送"})),
            ]
            if freed:
                for _request in requests:
                    await asyncio.to_thread(arrived.acquire)
                assert min(limits) > 60, "ディスクの混雑が数十秒続くと、順番が回る前に諦める"
            else:
                failures += await asyncio.gather(*requests, return_exceptions=True)
            writer.execute("ROLLBACK")
        if freed:
            started, _sent = await asyncio.gather(*requests)
            await ended(started["session_id"])
        else:
            assert all(isinstance(failure, ActionableError) and "保存していない" in str(failure) for failure in failures)
            assert session_errors.start_not_created_evidence(failures[0]) is not None
            assert delivery_class.parse(str(failures[1])) == delivery_class.RESENDABLE
    with agents_db.connect() as connection:
        assert connection.execute("SELECT count(*) FROM agents").fetchone()[0] == (2 if freed else 1)
        assert connection.execute("SELECT count(*) FROM messages WHERE kind='send'").fetchone()[0] == int(freed)


@pytest.mark.asyncio
async def test_start_nobody_takes_is_withdrawn_and_runs_on_the_current_side(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.takes = False
    monkeypatch.setattr(runner_client, "TAKE_SECONDS", 0.05)
    async with conversation(tmp_path, monkeypatch) as asker:
        with pytest.raises(ActionableError):
            await start_explore(asker, caller)
    with agents_db.connect() as connection:
        (row,) = connection.execute("SELECT id, state FROM agents").fetchall()
    assert row["state"] == "closed"
    assert runner.run(row["id"]) == 0
    assert place.prompts == [], "取り下げた起動をランナーも実行した"


@pytest.mark.asyncio
@pytest.mark.parametrize("starter", ["supervisor", "new-orchestrator", "orchestrator-command"])
async def test_process_loop_agents_belong_to_the_supervisor(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, starter: str
) -> None:
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(json.dumps({"supervisor_id": "root-session"}), encoding="utf-8")
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        orchestrator = await start_explore(asker, caller, "orchestrate")
        if starter == "supervisor":
            agent_id = orchestrator["session_id"]
            for message in ("伝言1", "伝言2"):
                await ended(agent_id)
                await agent_operations.send_message(agent_id, message)
            await ended(agent_id)
            assert [body.count('kind="plugin-resources"') for body in place.prompts] == [1, 0, 0]
    environment = {
        "supervisor": {},
        "new-orchestrator": {agents_db.AGENT_ENV: orchestrator["session_id"], "AGENT_TOOLKIT_DELEGATED_SESSION": "1"},
        "orchestrator-command": {
            delegated_session.RERUN_CALLER: orchestrator["session_id"],
            "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
            "ANTHROPIC_API_KEY": "dummy-connection-key",
        },
    }[starter]
    async with conversation(tmp_path, monkeypatch, **environment) as asker:
        started = await start_explore(asker, caller)
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, started["session_id"])
    assert agent is not None
    assert (agent["owner_root"], agent["owner_writer"]) == ("root-session", "root.json")
    assert (agent["launcher"], agent["parent_id"]) == ("root-session", None)
    assert "dummy-connection-key" not in agent["caller"]
    starter_id = json.loads(agent["caller"])["environment"].get(delegated_session.RERUN_CALLER)
    assert starter_id == (None if starter == "supervisor" else orchestrator["session_id"])


@pytest.mark.asyncio
async def test_failed_start_is_reported_without_a_second_attempt(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.start_error = RuntimeError("起動の失敗")
    async with conversation(tmp_path, monkeypatch) as asker:
        with pytest.raises(ActionableError, match="起動の失敗"):
            await start_explore(asker, caller)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "agy", "opencode"])
async def test_every_engine_runs_and_continues_on_the_new_side(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        started = await start_explore(asker, caller, f"{engine}:gpt-test/medium")
        agent_id = started["session_id"]
        assert agents_db.is_agent_id(agent_id) and started["engine"] == engine
        await ended(agent_id)
        assert (await agent_operations.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼1件" in out and "依頼2件" in out, out


@pytest.mark.asyncio
async def test_next_candidate_may_use_another_engine(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.missing = {"agy"}
    async with conversation(tmp_path, monkeypatch) as asker:
        started = await start_explore(asker, caller, f"agy:gemini-test/low,{HAIKU}")
        assert started["engine"] == "claude"


@pytest.mark.asyncio
async def test_agent_waiting_for_its_child_continues_and_returns_only_the_last_reply(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    place.waits_for_child = True
    tracked = threading.Event()
    waiting = threading.Event()
    step = runner.Runner._step

    async def observe_parent(self: runner.Runner) -> bool:
        done = await step(self)
        session = self.session
        if session is not None and "a2-child" in session.read_children().working:
            tracked.set()
            if session.awaiting_auto_resume:
                waiting.set()
        return done

    monkeypatch.setattr(runner.Runner, "_step", observe_parent)
    async with conversation(tmp_path, monkeypatch) as asker:
        parent = (await start_explore(asker, caller, "opencode:test/model"))["session_id"]
        child: dict[str, Any] = {
            "agent_id": "a2-child",
            "owner_root": "root-session",
            "owner_writer": "other.json",
            "launcher": None,
            "parent_id": parent,
            "cwd": str(caller),
            "caller": {},
            "plugin_root": "",
            "launch": {},
            "row": {"turn_seq": 1, "status": "running", "label": "子"},
        }
        with agents_db.connect() as connection:
            place.takes = False
            request = agents_db.create(connection, **child)
            assert await asyncio.to_thread(tracked.wait, 15)
            place.release.set()
            assert await asyncio.to_thread(waiting.wait, 15)
            assert agents_db.read(parent)["status"] == "running" and agents_db.pending_reports(connection, [parent]) == []  # ty: ignore[not-subscriptable]
            assert runner_wait.targets("root-session", "root.json", None, parent=parent) == ["a2-child"]
            agents_db.answer(connection, request, {})
            agents_db.finish_turn(
                connection,
                "a2-child",
                turn_seq=1,
                row=child["row"],
                result={
                    "status": "completed",
                    "turn_seq": 1,
                    "finalized_at": agents_db.now(),
                    "agent_message": "調査の回答",
                    "next_action": "調査を確認する",
                },
            )
        await ended(parent)
        assert len(place.prompts) == 2 and "a2-child" in place.prompts[1]
        assert "調査の回答" in place.prompts[1] and "agent_message_path=" in place.prompts[1]
        assert "調査を確認する" in place.prompts[1]
        assert not runner_wait.targets("root-session", "root.json", None, parent=parent)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼2件" in out and "依頼1件" not in out, out


@pytest.mark.asyncio
async def test_send_to_a_busy_engine_is_answered_at_once_and_delivered_next(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller, "agy:gemini-test/low"))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加", delivery_id="d"))["delivery"] == "queued"
        assert len(place.prompts) == 1
        place.release.set()
        await ended(agent_id)
        assert len(place.prompts) == 2 and "追加" in place.prompts[1]
        assert (await agent_calls.show(agent_id, delivery_id="d"))["delivery"]["mark"] == "accepted"


@pytest.mark.asyncio
async def test_runner_agent_starts_only_children_of_the_new_side(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch, **{agents_db.AGENT_ENV: "a2-parent"}) as asker:
        writer = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="write", model_type=HAIKU, model_override="user_instruction"
        )
        child = await start_explore(asker, caller)
        with agents_db.connect() as connection:
            children = [row["id"] for row in agents_db.children(connection, "a2-parent")]
        assert children == [writer["session_id"], child["session_id"]]


@pytest.mark.asyncio
async def test_handoff_replaces_the_conversation_and_keeps_the_agent(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        with pytest.raises(ActionableError, match="実行中"):
            await agent_operations.start(handoff_from=agent_id)
        place.release.set()
        await ended(agent_id)
        before = (await agent_calls.show(agent_id, verbose=True))["conversation_id"]
        for _ in range(2):
            successor = await agent_operations.start(handoff_from=agent_id, prompt="残りの工程")
            assert successor["session_id"] == agent_id and successor["cwd"] == str(caller)
            await ended(agent_id)
            await agent_operations.send_message(agent_id, "追加の指示")
            await ended(agent_id)
        assert agents_db.seat(before) == agent_id and len(agents_db.same_worker(before)) >= 2
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and all(f"依頼{number}件" in out for number in range(1, 6)), out
    assert "残りの工程" in place.prompts[-2] and "前任からの引き継ぎ" in place.prompts[-2]
    assert [body.count('kind="plugin-resources"') for body in place.prompts] == [1, 1, 0, 1, 0]


def _conversation_state(agent_id: str) -> tuple[Any, ...]:
    with agents_db.connect() as connection:
        selected = agents_db.agent(connection, agent_id)
        assert selected is not None
        return tuple(selected[name] for name in ("state", "conv_id", "resume", "row"))


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["failed", "killed"])
async def test_agent_whose_process_stopped_can_be_handed_off(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ending: str,
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, _message_id: True)
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        place.crashes = True
        await ended(agent_id)
        if ending == "failed":
            while _conversation_state(agent_id)[0] != "done":
                place.ensure()
                await ended(agent_id)
        place.crashes = False
        if ending == "killed":
            assert (await agent_operations.kill(agent_id))["status"] == "interrupted"
            await ended(agent_id)
        place.release.set()
        started_before = len(place.prompts)
        successor = await agent_operations.start(handoff_from=agent_id, prompt="残りの工程")
        assert successor["session_id"] == agent_id and "残りの工程" in place.prompts[started_before]
        await ended(agent_id)
        assert (await agent_operations.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and all(f"依頼{number}件" in out for number in (started_before + 1, started_before + 2)), out


@pytest.mark.asyncio
async def test_result_after_a_failed_agent_is_continued_is_delivered(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, _message_id: True)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        place.crashes = True
        await ended(agent_id)
        while _conversation_state(agent_id)[0] != "done":
            place.ensure()
            await ended(agent_id)
        place.crashes = False
        place.release.set()
        await agent_operations.send_message(agent_id, "続けて")
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and "続けて" in place.prompts[-1] and f"依頼{len(place.prompts)}件" in out, out


@pytest.mark.asyncio
async def test_a_turn_ending_as_the_agent_restarts_still_waits_for_its_child(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, _message_id: True)
    held: list[bool] = []
    resume = Engine.resume

    async def end_at_once(self: Engine, *args: Any, **options: Any) -> state.SessionState:
        session = await resume(self, *args, **options)
        held.append(resume_waits.holds_turn_result(session))
        return session

    monkeypatch.setattr(Engine, "resume", end_at_once)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        place.crashes = True
        await ended(agent_id)
        add_child("a2-child", agent_id, status="running", label="調査")
        place.crashes = False
        place.ensure()
        await until(lambda: held)
        assert held[0], "再開したターンの終わりで、動いている子を数えない"
        end_child("a2-child", "結果")
        place.release.set()


@pytest.mark.asyncio
async def test_a_handoff_to_another_directory_moves_the_agent_only_when_it_starts(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    moved = tmp_path / "moved"
    moved.mkdir()
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        await ended(agent_id)
        place.start_error = RuntimeError("起動を拒否した")
        with pytest.raises(ActionableError):
            await agent_operations.start(cwd=str(moved), handoff_from=agent_id)
        await ended(agent_id)
        assert [agent.cwd for agent in agents_db.launched()] == [str(caller)]
        place.start_error = None
        assert (await agent_operations.start(cwd=str(moved), handoff_from=agent_id))["cwd"] == str(moved)
        await ended(agent_id)
        await agent_operations.send_message(agent_id, "追加の指示")
        await ended(agent_id)
    (agent,) = agents_db.launched()
    assert agent.cwd == agents_db.rows()[0]["cwd"] == str(moved)


@pytest.mark.asyncio
async def test_failed_handoff_returns_to_the_previous_conversation(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    unavailable: set[str] = {"claude-session-2"}
    monkeypatch.setattr(
        runner_manager.RunnerManager,
        "_unavailable_reason",
        lambda _self, session: "usage limit" if session.session_id in unavailable else None,
    )
    async with conversation(tmp_path, monkeypatch):
        agent_id = (
            await agent_operations.start(
                str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
            )
        )["session_id"]
        await ended(agent_id)
        before = _conversation_state(agent_id)
        place.missing = {"opencode"}
        with pytest.raises(ActionableError):
            await agent_operations.start(
                handoff_from=agent_id, model_type=f"{HAIKU},opencode:test/model", model_override="user_instruction"
            )
        await ended(agent_id)
        assert _conversation_state(agent_id) == before and len(place.prompts) == 2
        with agents_db.connect() as connection:
            assert agents_db.runnable(connection, float("inf")) == []
        assert (await agent_operations.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        assert _conversation_state(agent_id)[1] == before[1]
        assert (await agent_operations.start(handoff_from=agent_id))["session_id"] == agent_id
        await ended(agent_id)


@pytest.mark.asyncio
async def test_handoff_starts_without_a_steward_that_knows_it(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        await ended(agent_id)
        place.takes = False
        assert (await agent_operations.start(handoff_from=agent_id))["session_id"] == agent_id
        await ended(agent_id)


@pytest.mark.asyncio
async def test_new_assignment_asks_for_a_handoff_of_the_same_agent(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        agent_id = (await agent_operations.start(str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU))["session_id"]
        await ended(agent_id)
        reply = await agent_operations.send_message(agent_id, "別の仕事", new_assignment=True)
        await ended(agent_id)
    assert reply["delivery"] == "reply_handoff_required" and reply["handoff_from"] == agent_id
    assert len(place.prompts) == 1, "交代を求めた追送を、前の会話へ渡した"


@pytest.mark.asyncio
async def test_lane_has_one_worker_until_it_ends_and_its_successor_may_take_over(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda predecessor, **_options: predecessor.prompt)
    path = lane_records.record_directory(str(tmp_path), "develop") / "lane-01.json"
    path.parent.mkdir(parents=True)
    record = {"lane": "lane-01", "worktree": str(caller), "record_path": str(path), "lane_started_at": agents_db.now()}
    path.write_text(json.dumps(record), encoding="utf-8")
    header = task_documents.task_prompt_header(pathlib.Path("/plugin/exec.subagent.md"))
    prompt = f"{header}\n担当種別: レーン担当\n所有登録: {path}"
    lane = lane_workers.Lane(path, record)

    async with conversation(tmp_path, monkeypatch) as asker:

        async def start() -> Any:
            override = "モデル設定の上書き: 工程=delegate; 指定値=claude:haiku/low; 区分=user_instruction。"
            with state.MODEL_OVERRIDE_RECORD.set(override):
                return await runner_client.start(asker, "delegate", prompt, str(caller), label=None, model_type=HAIKU)

        worker = (await start())["session_id"]
        assert lane_workers.is_working(lane)
        with pytest.raises(ActionableError, match=f"session_id={worker}"):
            await start()
        assert len(place.prompts) == 1, "同じレーンで2人目を始めた"
        place.release.set()
        await ended(worker)
        assert not lane_workers.is_working(lane)
        assert (await agent_operations.start(handoff_from=worker))["session_id"] == worker
        await ended(worker)
    assert len(place.prompts) == 2


@pytest.mark.asyncio
async def test_contract_change_reaches_the_agent_and_its_record(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    request = "## 目的\n\n原稿を整える。\n\n## 完遂事項\n\n- 担当A: 書式確認\n\n## 守る制約\n\n- 公開しない。"
    async with conversation(tmp_path, monkeypatch):
        agent_id = (await agent_operations.start(str(caller), prompt=request, mode="explore", model_type=HAIKU))["session_id"]
        await ended(agent_id)
        contract = delegated_session.prompt_own_request_path(
            agents_db.launch_text("prompt", [agent_id])[agent_id], managed_temp.temp_root_path()
        )
        assert contract is not None
        reply = await agent_operations.send_message(agent_id, "担当Bへ訂正する。", contract_changes={"担当A": "担当B"})
        await ended(agent_id)
    assert not reply.get("warnings"), reply
    assert "work-contract-update" in place.prompts[-1] and "担当Bへ訂正する。" in place.prompts[-1]
    assert "- 担当B: 書式確認" in contract.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_first_save_of_a_conversation_waits_for_the_disk(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner_requests, "SAVE_SECONDS", 0.0)
    saved: list[bool] = []
    update = agents_db.update

    def record(connection: Any, agent_id: str, *, synced: bool = True, **options: Any) -> None:
        update(connection, agent_id, synced=synced, **options)
        if options.get("conv_id") is not None:
            saved.append(synced)

    started = runner_manager.RunnerManager._save_started_session

    async def after_periodic_saves(self: runner_manager.RunnerManager, session: state.SessionState) -> Any:
        await until(lambda: bool(saved))
        session.touch()
        await until(lambda: len(saved) > 1)
        return await started(self, session)

    monkeypatch.setattr(agents_db, "update", record)
    monkeypatch.setattr(runner_manager.RunnerManager, "_save_started_session", after_periodic_saves)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        assert saved[:2] == [True, False]
        place.release.set()
        await ended(agent_id)
