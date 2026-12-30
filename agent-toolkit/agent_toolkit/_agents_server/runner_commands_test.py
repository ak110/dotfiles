from __future__ import annotations

import asyncio
import contextvars
import datetime
import json
import pathlib
import threading
import time
from typing import Any
from unittest import mock

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agent_operations,
    agents_wait,
    allocation_review,
    direct_context,
    runner_wait,
    wait_targets,
)
from agent_toolkit._common import agents_db, delivery_class
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import agent_calls
from agent_toolkit._testing.delegation_flow_support import _REQUEST
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Engine, Place, add_child, conversation, ended
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


async def _ended_agent(caller: pathlib.Path, place: Place) -> str:
    place.release.set()
    started = await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU)
    await ended(started["session_id"])
    return started["session_id"]


async def _atk(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[object, str, str]:
    def run() -> object:
        with mock.patch.object(direct_context, "current", direct_context.CURRENT.get), pytest.raises(SystemExit) as stopped:
            atk.main(["agents", *arguments])
        return stopped.value.code

    capsys.readouterr()
    code = await asyncio.get_running_loop().run_in_executor(None, contextvars.Context().run, run)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


async def _operate(capsys: pytest.CaptureFixture[str], command: str, **arguments: Any) -> tuple[object, str, str]:
    return await _atk(capsys, command, "--arguments", json.dumps(arguments))


@pytest.mark.asyncio
async def test_agent_prefix_must_identify_one_agent_before_acting(capsys: pytest.CaptureFixture[str]) -> None:
    first = "a2-12345678-1111-4111-8111-111111111111"
    second = "a2-12345678-2222-4222-8222-222222222222"
    add_child(first, None, status="completed", label="先")
    for target in ("a2-1234567", "a2-12345679", "a2-1234567?"):
        code, out, err = await _atk(capsys, "show", target)
        assert code == 2 and not out and "unknown session" in err
    add_child(second, None, status="completed", label="後", received=True)
    for command in (
        ("wait", first, "a2-12345678"),
        ("effort", "up", "a2-12345678"),
        ("stop", "a2-12345678"),
        ("transfer-ownership", "--session-id", "a2-12345678"),
        ("start", "--handoff-from", "a2-12345678"),
        ("start-submit", "12345678-3333-4333-8333-333333333333", "--handoff-from", "a2-12345678"),
    ):
        code, out, err = await _atk(capsys, *command)
        assert code in (1, 2) and not out and first in err and second in err
    with agents_db.connect() as connection:
        assert [row["agent_id"] for row in agents_db.pending_reports(connection, [first, second])] == [first]
        assert not any(agents_db.stop_requested(connection, target) for target in (first, second))
    code, out, _ = await _atk(capsys, "show", "a2-12345678-2")
    assert code == 0 and json.loads(out)["session_id"] == second


@pytest.mark.asyncio
async def test_same_text_sent_again_after_success_is_a_new_request(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        for sent in (2, 3):
            code, out, _err = await _operate(capsys, "send-message", session_id=agent_id, prompt="続けて")
            assert code == 0 and json.loads(out)["delivery"] == "reply_started"
            await ended(agent_id)
            assert len(place.prompts) == sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "arguments", "reason"),
    [
        pytest.param("send-message", {"prompt": "本文", "contract_changes": ["変更"]}, "contract_changes", id="wrong-type"),
        pytest.param("kill", {"timeout": "すぐ"}, "timeout", id="not-a-number"),
    ],
)
async def test_invalid_arguments_are_refused_without_acting(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    arguments: dict[str, Any],
    reason: str,
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        code, out, err = await _operate(capsys, command, session_id=agent_id, **arguments)
        await ended(agent_id)
    assert code == 1 and reason in err and "次の操作: " in err and not out
    assert len(place.prompts) == 1


@pytest.mark.asyncio
async def test_kill_reads_the_text_false_as_false_and_refusals_tell_the_delivery_class(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        assert (await _operate(capsys, "kill", session_id=agent_id[:11], stop="false"))[0] == 0
        await ended(agent_id)
        assert (await _operate(capsys, "send-message", session_id=agent_id, prompt="続けて"))[0] == 0
        await ended(agent_id)
        assert (await _operate(capsys, "stop", session_id=agent_id[:11]))[0] == 0
        await ended(agent_id)
        code, _out, err = await _operate(capsys, "send-message", session_id=agent_id, prompt="まだ続ける")
    assert code == 1 and delivery_class.parse(err) == delivery_class.REJECTED


@pytest.mark.asyncio
async def test_show_tells_whether_a_message_reached_the_agent(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        assert (await _operate(capsys, "send-message", session_id=agent_id[:11], prompt="続けて", delivery_id="sent"))[0] == 0
        await ended(agent_id)
        for delivery_id, mark in (("sent", "accepted"), ("never", "not_delivered")):
            _code, out, _err = await _atk(capsys, "show", agent_id[:11], "--delivery-id", delivery_id)
            by_tool = (await agent_calls.show(agent_id, delivery_id=delivery_id))["delivery"]
            assert json.loads(out)["delivery"] == by_tool
            assert (by_tool["delivery_id"], by_tool["mark"]) == (delivery_id, mark)


@pytest.mark.asyncio
async def test_undelivered_message_can_be_sent_again_with_the_same_delivery_id(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise delivery_class.mark(ActionableError("空きがない", next_action="待って送り直す"), delivery_class.RESENDABLE)

    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        code, out, _ = await _atk(capsys, "wait", agent_id[:11])
        assert code == 0
        previous = json.loads(out)
        with monkeypatch.context() as unavailable:
            unavailable.setattr(Engine, "resume", refuse)
            code, _out, err = await _operate(capsys, "send-message", session_id=agent_id, prompt="続けて")
            await ended(agent_id)
        assert code == 1 and delivery_class.parse(err) == delivery_class.RESENDABLE
        code, out, _ = await _atk(capsys, "wait", agent_id)
        assert code == 0
        receipt = json.loads(out)
        assert receipt["status"] == "already_received" and "新しい依頼" in receipt["next_action"]
        assert receipt["agent_message_path"] == previous["agent_message_path"] and "agent_message" not in receipt
        assert datetime.datetime.fromisoformat(receipt["received_at"]).tzinfo is not None
        assert (await _operate(capsys, "send-message", session_id=agent_id, prompt="続けて"))[0] == 0
        await ended(agent_id)
        code, out, _ = await _atk(capsys, "wait", agent_id)
        assert code == 0 and "依頼2件" in json.loads(out)["agent_message"]
    assert len(place.prompts) == 2


@pytest.mark.asyncio
async def test_agent_that_never_started_is_shown_as_failed(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    place.start_error = RuntimeError("起動の失敗")
    async with conversation(tmp_path, monkeypatch):
        with pytest.raises(ActionableError):
            await _ended_agent(caller, place)
        with agents_db.connect() as connection:
            (agent_id,) = connection.execute("SELECT id FROM agents").fetchone()
        shown = json.loads((await _atk(capsys, "show", agent_id))[1])
    assert shown["status"] == "failed" and "起動の失敗" in shown["error"]["message"]


@pytest.mark.asyncio
async def test_show_of_a_running_agent_tells_how_long_it_has_been_silent(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU)
        shown = json.loads((await _atk(capsys, "show", started["session_id"]))[1])
        place.release.set()
        await ended(started["session_id"])
    assert shown["seconds_since_activity"] >= 0


@pytest.mark.asyncio
async def test_failed_allocation_review_keeps_the_answer_of_its_agent(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = await _ended_agent(caller, place)
        detail = allocation_review._completion_detail("root", agent_id, {"status": "completed"})  # noqa: SLF001
    assert detail == "結果: 依頼1件"


@pytest.mark.asyncio
async def test_wait_that_reached_its_limit_describes_the_agent(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU, label="調べ")
        capsys.readouterr()
        await asyncio.to_thread(lambda: agents_wait.wait_for_result(deadline=time.monotonic()))
        waited = json.loads(capsys.readouterr().out)
        place.release.set()
        await ended(started["session_id"])
    assert (waited["session_id"], waited["label"]) == (started["session_id"], "調べ")
    assert waited["seconds_since_activity"] >= 0


@pytest.mark.asyncio
async def test_wait_checks_the_id_without_filtering_other_results(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        first = await _ended_agent(caller, place)
        place.release.clear()
        second = (await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        code, out, err = await _atk(capsys, "wait", first, "unknown")
        assert code == 2 and not out and "unknown" in err and "待機対象" in err
        code, out, _ = await _atk(capsys, "wait", second)
        assert code == 0 and json.loads(out)["session_id"] == first
        place.release.set()
        await ended(second)
        code, out, _ = await _atk(capsys, "wait")
        assert code == 0 and json.loads(out)["session_id"] == second


@pytest.mark.asyncio
async def test_wait_reports_previous_receipts_separately_from_new_results(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        first = await _ended_agent(caller, place)
        place.release.clear()
        second = (await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        code, out, _ = await _atk(capsys, "wait", first, second)
        assert code == 0 and json.loads(out)["session_id"] == first
        place.release.set()
        await ended(second)
        code, out, _ = await _atk(capsys, "wait", first, second)
        assert code == 0
        prior, fresh = map(json.loads, out.splitlines())
        assert (prior["session_id"], prior["status"]) == (first, "already_received")
        assert (fresh["session_id"], fresh["status"]) == (second, "completed")
        code, out, _ = await _atk(capsys, "wait", second)
        assert code == 0 and json.loads(out)["agent_message_path"] == fresh["agent_message_path"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("caller", "place")
@pytest.mark.parametrize("before_collect", [False, True])
async def test_wait_recognizes_mcp_receipt_inside_wait_lock(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    before_collect: bool,
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = "a2-completed"
        add_child(agent_id, None, status="completed", label="調査")
        receipt = tmp_path / "receipt.json"
        code, previous, _ = await _atk(capsys, "wait", agent_id, "--receipt-file", str(receipt))
        assert code == 0
        boundary = runner_wait.collect if before_collect else wait_targets.retain_wait_targets

        def receive(*args: Any, **kwargs: Any) -> Any:
            runner_wait.receive(receipt)
            return boundary(*args, **kwargs)

        monkeypatch.setattr(runner_wait if before_collect else wait_targets, boundary.__name__, receive)
        code, out, _ = await _atk(capsys, "wait", agent_id)
        assert code == 0
        row = json.loads(out)
        assert row["status"] == "already_received"
        assert row["agent_message_path"] == json.loads(previous)["agent_message_path"]


@pytest.mark.asyncio
async def test_wait_rechecks_resumed_agent_when_predecessor_received_the_other(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch):
        first = await _ended_agent(caller, place)
        assert (await _atk(capsys, "wait", first))[0] == 0
        second = "a2-second"
        add_child(second, None, status="completed", label="調査")
        receipt = tmp_path / "receipt.json"
        assert (await _atk(capsys, "wait", second, "--receipt-file", str(receipt)))[0] == 0
        waiting, resume = threading.Event(), threading.Event()
        acquire = agents_wait.acquire_lock

        def pause(*args: Any, **kwargs: Any) -> None:
            waiting.set()
            resume.wait()
            acquire(*args, **kwargs)

        monkeypatch.setattr(agents_wait, "acquire_lock", pause)
        pending = asyncio.create_task(_atk(capsys, "wait", first, second))
        try:
            await asyncio.to_thread(waiting.wait)
            place.release.clear()
            await agent_operations.send_message(first, prompt="続けて")
            runner_wait.receive(receipt)
        finally:
            resume.set()
        code, out, _ = await pending
        place.release.set()
        await ended(first)
        assert code == 3
        assert [(row["session_id"], row["status"]) for row in map(json.loads, out.splitlines())] == [
            (second, "already_received"),
            (first, "running"),
        ]


@pytest.mark.asyncio
async def test_list_tells_apart_same_named_agents_of_different_repositories(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    other = tmp_path / "other-repository"
    other.mkdir()
    async with conversation(tmp_path, monkeypatch):
        started = {
            (
                await agent_operations.start(
                    str(place_of_work), prompt=_REQUEST, mode="explore", model_type=HAIKU, label="lane-51-exec"
                )
            )["session_id"]: str(place_of_work)
            for place_of_work in (caller, other)
        }
        rows = json.loads((await _atk(capsys, "list"))[1])["sessions"]
        place.release.set()
        for agent_id in started:
            await ended(agent_id)
    assert {row["session_id"]: row["cwd"] for row in rows} == started
    assert {row["label"] for row in rows} == {"lane-51-exec"}
