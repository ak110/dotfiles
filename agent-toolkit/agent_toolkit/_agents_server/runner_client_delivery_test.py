from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    caller_credentials,
    runner,
    runner_client,
    runner_manager,
    runner_requests,
    session_handoff,
    steward,
    turn_state,
)
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import (
    agents_db,
    delivery_class,
    effort,
    runtime_environment,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import agent_calls
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Hold, Place, conversation, ended, start_explore, until
from agent_toolkit._testing.runner_support import _hold as _hold
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.parametrize("while_creating", [True, False])
async def test_cancelled_start_closes_the_agent(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, while_creating: bool
) -> None:
    place.takes = False
    created = threading.Event()
    waiting = threading.Event()
    create = runner_client._create

    def slow_create(*arguments: Any, **values: Any) -> int:
        message_id = create(*arguments, **values)
        created.set()
        if while_creating:
            waiting.wait()
        return message_id

    monkeypatch.setattr(runner_client, "_create", slow_create)
    monkeypatch.setattr(steward, "ensure", lambda: None if while_creating else waiting.set())
    async with conversation(tmp_path, monkeypatch) as asker:
        task = asyncio.create_task(start_explore(asker, caller))
        await until(created.is_set if while_creating else waiting.is_set)
        task.cancel()
        await asyncio.sleep(0)
        waiting.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        (row,) = agents_db.rows()
        assert await asyncio.to_thread(runner.run, row["session_id"]) == 0
    assert agents_db.rows() == [] and place.prompts == []


@pytest.mark.asyncio
async def test_unanswered_send_is_kept_once(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, place: Place) -> None:
    del place
    monkeypatch.setattr(steward, "ensure", lambda: None)
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id="a2-busy",
            owner_root="root-session",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            cwd=str(tmp_path),
            caller={},
            plugin_root="",
            launch={},
            row={"turn_seq": 1, "status": "running", "prompt": _REQUEST},
        )
    for _ in range(2):
        reply = await runner_client.send("a2-busy", {"prompt": "続けて"}, timeout=0, delivery_id="same")
        assert reply["delivery"] == "reply_queued"
    with agents_db.connect() as connection:
        assert [row["kind"] for row in agents_db.open_requests(connection, "a2-busy")] == ["start", "send"]
    with pytest.raises(ActionableError, match="unknown session"):
        await runner_client.send("a2-none", {"prompt": "続けて"}, timeout=0)


@pytest.mark.asyncio
async def test_start_stopped_before_anyone_takes_it_is_not_restarted(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.takes = False
    interrupt_requested = asyncio.Event()
    respond = runner_client._response

    async def expire_start_after_interrupt(message_id: int, timeout: float) -> dict[str, Any]:
        if timeout == runner_client.TAKE_SECONDS:
            await interrupt_requested.wait()
            timeout = 0
        else:
            interrupt_requested.set()
        return await respond(message_id, timeout)

    monkeypatch.setattr(runner_client, "_response", expire_start_after_interrupt)
    async with conversation(tmp_path, monkeypatch) as asker:
        task = asyncio.create_task(start_explore(asker, caller))
        await until(agents_db.rows)
        (row,) = agents_db.rows()
        assert (await agent_operations.kill(row["session_id"]))["status"] == "interrupted"
        with pytest.raises(ActionableError, match="中断された"):
            await task


@pytest.mark.parametrize("handoff", [False, True])
@pytest.mark.asyncio
async def test_taken_opening_can_be_checked_after_timeout(
    caller: pathlib.Path, place: Place, hold: Hold, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, handoff: bool
) -> None:
    now = 0.0

    def monotonic() -> float:
        nonlocal now
        if hold.entered.is_set():
            now += 60
            assert now <= 600, "引き取った依頼の応答を待ち続けた"
        return now

    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        previous = None
        if handoff:
            monkeypatch.setattr(session_handoff, "prepare_prompt", lambda *_args, **_options: "引き継ぎ")
            started = await agent_operations.start(
                str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
            )
            previous = started["session_id"]
            await ended(previous)
        hold.close()
        monkeypatch.setattr(runner_client, "time", SimpleNamespace(monotonic=monotonic, time=time.time))
        with pytest.raises(ActionableError) as refused:
            if previous is not None:
                await agent_operations.start(handoff_from=previous)
            else:
                await start_explore(asker, caller)
        (row,) = agents_db.rows()
        agent_id = row["session_id"]
        assert hold.entered.is_set() and "保存済み" in refused.value.message
        assert f"atk agents show {agent_id}" in refused.value.next_action
        hold.opened.set()
        await ended(agent_id)
        assert (await agent_calls.show(agent_id))["status"] == "completed"
        assert len(place.prompts) == (2 if handoff else 1)


@pytest.mark.asyncio
async def test_agent_never_changes_who_pays_after_its_process_stops(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_toolkit._agents_server.conversation_inputs.recorded", lambda *_arguments: True)
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)
    seen: list[str | None] = []
    created = runner.Runner.__init__

    def record(self: runner.Runner, *arguments: Any) -> None:
        created(self, *arguments)
        seen.append(self.caller.environment.get("ANTHROPIC_API_KEY"))

    monkeypatch.setattr(runner.Runner, "__init__", record)
    place.skips_backoff = False
    place.crashes = True
    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value") as asker:
        starting = asyncio.create_task(start_explore(asker, caller))
        await until(lambda: seen)
        await asyncio.to_thread(place.threads[0].join)
        place.skips_backoff = True
        agent_id = (await starting)["session_id"]
        assert agents_db.is_agent_id(agent_id)
        await ended(agent_id)
        place.crashes = False
        place.release.set()
        await until(lambda: (agents_db.read(agent_id) or {})["status"] == "failed")
        await ended(agent_id)
        place.skips_backoff = False
        assert len(place.prompts) == 1, "値のない再開で会話を動かした"
        with agents_db.connect() as connection:
            (report,) = agents_db.pending_reports(connection, [agent_id])
            assert "ANTHROPIC_API_KEY" in json.loads(report["body"])["error"]["message"]
        assert (await agent_operations.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
    assert seen == ["dummy-value", None, "dummy-value"] and len(place.prompts) == 2
    async with conversation(tmp_path, monkeypatch):
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY") as refused:
            await agent_operations.send_message(agent_id, "値を持たないセッションから続ける")
        assert delivery_class.classify(refused.value) == delivery_class.REJECTED
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY"):
            await _start_child(asker, caller, agent_id)
        await runner_client.stop(agent_id)
    assert len(place.prompts) == 2
    with agents_db.connect() as connection:
        assert "dummy-value" not in "".join(connection.iterdump())


async def _start_child(asker: Any, cwd: pathlib.Path, parent: str) -> None:
    caller = runtime_environment.current()
    assert caller is not None
    environment = {**caller.environment, agents_db.AGENT_ENV: parent}
    with runtime_environment.bind(runtime_environment.CallerContext(environment, caller.cwd)):
        await start_explore(asker, cwd)


@pytest.mark.asyncio
async def test_credentials_reach_the_runner_without_being_stored(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str | None] = []
    direct: list[threading.Thread] = []

    def spawn(module: str, agent_id: str, *, plugin_root: pathlib.Path, withheld: dict[str, str]) -> None:
        assert module == "runner" and (plugin_root / "agent_toolkit").is_dir()
        with agents_db.connect() as connection:
            assert agents_db.runnable(connection, time.time()) == [], "常駐も同じ担当を始める"
            waiting = agents_db.open_requests(connection, agent_id)
            assert len(agents_db.runnable(connection, time.time() + runner_client.DIRECT_SECONDS)) == len(waiting)
        direct.append(threading.Thread(target=runner.run, args=(agent_id, withheld)))
        direct[-1].start()

    created = runner.Runner.__init__

    def record(self: runner.Runner, *arguments: Any) -> None:
        created(self, *arguments)
        seen.append(self.caller.environment.get("SERVICE_API_KEY"))

    monkeypatch.setattr(runner.Runner, "__init__", record)
    monkeypatch.setattr(runner_client.allocation_trigger, "enabled", lambda: False)
    monkeypatch.setattr(steward, "spawn", spawn)
    place.takes = False
    place.release.set()
    async with conversation(tmp_path, monkeypatch, SERVICE_API_KEY="dummy-value"):
        started = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        await asyncio.to_thread(direct[0].join)
        monkeypatch.setattr(effort, "cli_levels", lambda *_arguments: ("low", "medium"))
        launcher = {"CLAUDE_CODE_SESSION_ID": "root-session", "SERVICE_API_KEY": "dummy-value"}
        assert "error" not in await runner_client.change_effort(agent_id, "up", launcher)
        await asyncio.to_thread(direct[1].join)
        assert (await agent_operations.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await asyncio.to_thread(direct[2].join)
    assert seen == ["dummy-value"] * 3
    with agents_db.connect() as connection:
        assert "dummy-value" not in "".join(connection.iterdump())


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["agy", "opencode"])
async def test_queued_send_returns_only_the_final_result(
    caller: pathlib.Path,
    place: Place,
    hold: Hold,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller, f"{engine}:test/low"))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加"))["delivery"] == "queued"
        hold.close()
        place.release.set()
        await until(hold.entered.is_set)
        assert (await agent_calls.show(agent_id))["status"] == "running"
        with agents_db.connect() as connection:
            assert not agents_db.pending_reports(connection, [agent_id])
            hold.opened.set()
            await until(lambda: agents_db.pending_reports(connection, [agent_id]))
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼1件" not in out and out.count("依頼2件") == 1, out
        assert await runner_client.stop(agent_id) == {}


@pytest.mark.parametrize("engine", ["agy", "opencode"])
@pytest.mark.asyncio
async def test_crash_after_taking_a_held_assignment_preserves_the_result_on_handoff(
    caller: pathlib.Path,
    place: Place,
    hold: Hold,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
) -> None:
    monkeypatch.setattr(runner_requests, "SAVE_SECONDS", 0 if engine == "agy" else float("inf"))
    monkeypatch.setattr(runner_requests.conversation_inputs, "recorded", lambda *_args: False)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller, f"{engine}:test/low"))["session_id"]
        assert (await agent_operations.send_message(agent_id, "別の仕事", new_assignment=True))["delivery"] == "queued"
        hold.close()
        place.release.set()
        await until(hold.entered.is_set)
        place.crashes = True
        await ended(agent_id)
        with agents_db.connect() as connection:
            (request,) = agents_db.open_requests(connection, agent_id)
            assert request["taken_by"] is not None
            assert not agents_db.pending_reports(connection, [agent_id])
            place.crashes = False
            hold.opened.set()
            place.ensure()
            await ended(agent_id)
            response = json.loads(agents_db.message(connection, request["id"])["response"])
            assert response["delivery"] == "reply_handoff_required"
        assert len(place.prompts) == 1
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and out.count("依頼1件") == 1, out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "resends"),
    [
        (delivery_class.mark(ActionableError("起動できない", next_action="送り直す"), delivery_class.RESENDABLE), True),
        (RuntimeError("起動できない"), False),
        ({"delivery": "reply_failed", "error": {"message": "起動できない"}}, True),
        ({"delivery": "reply_ambiguous", "error": {"message": "起動できない"}}, False),
    ],
    ids=["resendable", "undetermined", "failed", "ambiguous"],
)
async def test_queued_send_that_cannot_be_delivered_is_reported_by_the_wait(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception | dict[str, Any],
    resends: bool,
) -> None:
    async def refuse(*_arguments: Any, **_options: Any) -> dict[str, Any]:
        if isinstance(failure, Exception):
            raise failure
        return dict(failure)

    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller, "agy:test/low"))["session_id"]
        assert (await agent_operations.send_message(agent_id, "追加の本文"))["delivery"] == "queued"
        monkeypatch.setattr(runner_manager.RunnerManager, "send_message", refuse)
        place.release.set()
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼1件" in out, out
        assert "起動できない" in out and "追加の本文" in out, out
        assert ("送り直す" in out, "送り直さない" in out) == (resends, not resends), out


@pytest.mark.asyncio
async def test_send_asks_for_a_handoff_when_the_preferred_candidate_recovered(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    monkeypatch.setattr(runner_manager.RunnerManager, "_preferred_candidate_recovered", AsyncMock(return_value=True))
    work = tmp_path / "work"
    work.mkdir()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, work))["session_id"]
        await ended(agent_id)
        assert (await agent_operations.send_message(agent_id, "続けて"))["delivery"] == "reply_handoff_required"
        await ended(agent_id)
        monkeypatch.setattr(runner_manager.RunnerManager, "_preferred_candidate_recovered", AsyncMock(return_value=False))
        work.rmdir()
        with pytest.raises(ActionableError) as refused:
            await agent_operations.send_message(agent_id, "まだ続けて")
    assert refused.value.next_action is not None and "--handoff-from" in refused.value.next_action


@pytest.mark.asyncio
async def test_send_answered_by_the_time_limit_is_reported_when_it_fails_later(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        monkeypatch.setattr(runner_manager.RunnerManager, "send_message", AsyncMock(side_effect=RuntimeError("起動できない")))
        place.takes = False
        assert (await agent_operations.send_message(agent_id, "追加の本文", timeout=0.1))["delivery"] == "reply_queued"
        place.takes = True
        place.ensure()
        for thread in place.threads:
            await asyncio.to_thread(thread.join)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "起動できない" in out and "追加の本文" in out, out


@pytest.mark.asyncio
async def test_send_while_waiting_for_a_child_does_not_report_the_waiting_reply(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = {
        "status": "completed",
        "agent_message": "待機中: a2-child",
        "error": {turn_state.HELD_RESULT_FINALIZED_KEY: True},
    }
    send = runner_manager.RunnerManager.send_message
    previous = [waiting, {"status": "completed", "agent_message": "渡す間に終わった返答"}]

    async def deliver(self: runner_manager.RunnerManager, session_id: str, prompt: str, **options: Any) -> Any:
        return {**await send(self, session_id, prompt, **options), "previous_result": previous.pop(0)}

    monkeypatch.setattr(runner_manager.RunnerManager, "send_message", deliver)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        for body in ("途中の追加", "次の追加"):
            await agent_operations.send_message(agent_id, body)
        place.release.set()
        await ended(agent_id)
        with agents_db.connect() as connection:
            reports = agents_db.pending_reports(connection, [agent_id])
    messages = [json.loads(report["body"])["agent_message"] for report in reports]
    assert "待機中: a2-child" not in messages and "渡す間に終わった返答" in messages, messages


@pytest.mark.asyncio
async def test_handoff_never_changes_who_pays(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)
    place.skips_backoff = False
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()

    def saved(agent_id: str) -> str:
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
            assert selected is not None
            return selected["caller"]

    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value") as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
        before = saved(agent_id)
        place.start_error = RuntimeError("始められない")
        with pytest.raises(ActionableError):
            await agent_operations.start(handoff_from=agent_id)
        place.start_error = None
        await ended(agent_id)
        assert saved(agent_id) == before
    started = len(place.prompts)
    async with conversation(tmp_path, monkeypatch) as asker:
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY"):
            await agent_operations.start(handoff_from=agent_id)
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY"):
            await agent_operations.send_message(agent_id, "値を持たないセッションから続ける")
        monkeypatch.setattr(orchestrator_identity, "supervisor_of_agent", lambda _agent: "supervisor")
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY"):
            await _start_child(asker, caller, agent_id)
    assert saved(agent_id) == before and len(place.prompts) == started


@pytest.mark.asyncio
async def test_send_that_meets_the_end_of_the_agent_keeps_who_pays(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)
    place.skips_backoff = False
    closing, proceed = threading.Event(), threading.Event()
    close = runner_manager.RunnerManager.close

    async def slow_close(self: runner_manager.RunnerManager) -> None:
        closing.set()
        await asyncio.to_thread(proceed.wait)
        await close(self)

    monkeypatch.setattr(runner_manager.RunnerManager, "close", slow_close)
    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value") as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        place.release.set()
        await asyncio.to_thread(closing.wait)
        sending = asyncio.create_task(agent_operations.send_message(agent_id, "続けて"))
        with agents_db.connect() as connection:
            await until(lambda: agents_db.open_requests(connection, agent_id))
        proceed.set()
        assert (await sending)["delivery"] == "reply_started"
        await ended(agent_id)
    assert len(place.prompts) == 2


@pytest.mark.asyncio
async def test_send_during_a_failed_handoff_continues_with_the_previous_credentials(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)
    place.skips_backoff = False
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    paid: list[str | None] = []
    resume = runner_manager.RunnerManager.send_message

    async def record(self: runner_manager.RunnerManager, *arguments: Any, **options: Any) -> Any:
        paid.append(runtime_environment.environment().get("ANTHROPIC_API_KEY"))
        return await resume(self, *arguments, **options)

    async def refuse(self: runner_manager.RunnerManager, *_arguments: Any, **_options: Any) -> Any:
        with agents_db.connect() as connection:
            assert agents_db.post(connection, agent_id, "send", {"prompt": "続けて"}) is not None
        raise RuntimeError("始められない")

    monkeypatch.setattr(runner_manager.RunnerManager, "send_message", record)
    monkeypatch.setattr(runner_manager.RunnerManager, "start_handoff", refuse)
    async with conversation(tmp_path, monkeypatch) as asker:
        agent_id = (await start_explore(asker, caller))["session_id"]
        await ended(agent_id)
    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value"):
        with pytest.raises(ActionableError):
            await agent_operations.start(handoff_from=agent_id)
        await ended(agent_id)
        place.ensure()
        await until(lambda: len(place.prompts) == 2)
        await ended(agent_id)
    assert paid == [None]


@pytest.mark.asyncio
async def test_named_instruction_with_a_supplement_reaches_the_agent_once(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    named = {"instruction": "保存開始", "params": {"要求識別子": "request-1"}}
    extra = "既存項目: 読み物であり入力ではない"
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
            cwd=str(caller),
            role="add-wi",
            params={"投入する要求": "投入先: github.com/ak110/dotfiles\n\n要求の本文"},
        )
        agent_id = started["session_id"]
        await ended(agent_id)
        with pytest.raises(ActionableError):
            await agent_operations.send_message(agent_id, instruction="保存開始", prompt=extra)
        assert len(place.prompts) == 1
        for given in ({**named, "prompt": extra}, named):
            assert (await agent_calls.call("send_message", {"session_id": agent_id, **given}))["delivery"] == "reply_started"
            await ended(agent_id)
    with_supplement, without = place.prompts[1:]
    for delivered in (with_supplement, without):
        assert delivered.count("保存開始") == 1 and delivered.count("要求識別子: request-1") == 1
    assert with_supplement.count(extra) == 1 and extra not in without
