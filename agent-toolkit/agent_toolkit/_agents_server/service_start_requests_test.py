import asyncio
import json
import uuid

import pytest
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import service_start_requests
from agent_toolkit._common.next_action import ActionableError


@pytest.mark.asyncio
async def test_handoff_reservation_is_atomic_and_status_is_owner_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(service_start_requests, "process_alive", lambda process: process == "live")
    first = service_start_requests.StartRequests(tmp_path, "live")
    second = service_start_requests.StartRequests(tmp_path, "next")
    predecessor = "old-session"
    request_id = first.handoff_id(predecessor)
    query = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})

    async def unexpected_start(_params):
        pytest.fail("状態照会が起動を実行した")

    reserved = await asyncio.gather(
        first.reserve_handoff("owner", predecessor, str(tmp_path)),
        second.reserve_handoff("owner", predecessor, str(tmp_path)),
        return_exceptions=True,
    )
    [record] = [value for value in reserved if isinstance(value, dict)]
    [duplicate] = [value for value in reserved if isinstance(value, ActionableError)]
    assert "受付済み" in duplicate.message
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: True)
    assert (await second.call("owner", query, unexpected_start)).structured_content["request_status"] == "pending"
    with pytest.raises(ActionableError, match="利用できません"):
        await second.reserve_handoff("other", predecessor, str(tmp_path))
    assert (await second.call("other", query, unexpected_start)).structured_content["request_status"] == "not_found"

    await first.update_handoff(predecessor, {**record, "candidate": "new-session"})
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: False)
    state = (await second.call("owner", query, unexpected_start)).structured_content
    assert state["request_status"] == "unknown" and state["handoff_candidate"] == "new-session"
    with pytest.raises(ActionableError, match="受付済み"):
        await second.reserve_handoff("owner", predecessor, str(tmp_path))
    with pytest.raises(ActionableError, match="受付済み"):
        await second.reserve_handoff("owner", predecessor, str(tmp_path), retry_failed=request_id)


@pytest.mark.asyncio
async def test_explicit_failed_token_authorizes_exactly_one_new_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: True)
    first = service_start_requests.StartRequests(tmp_path, "first")
    second = service_start_requests.StartRequests(tmp_path, "second")
    predecessor = "old-session"
    first_id = first.handoff_id(predecessor)
    record = await first.reserve_handoff("owner", predecessor, str(tmp_path))
    with pytest.raises(ActionableError, match="受付済み"):
        await second.reserve_handoff("owner", predecessor, str(tmp_path), retry_failed=first_id)
    await first.update_handoff(
        predecessor, {**record, "state": "failed", "diagnostics": [service_start_requests.HANDOFF_FAILED]}
    )
    outcomes = await asyncio.gather(
        first.reserve_handoff("owner", predecessor, str(tmp_path), retry_failed=first_id),
        second.reserve_handoff("owner", predecessor, str(tmp_path), retry_failed=first_id),
        return_exceptions=True,
    )
    [retry] = [value for value in outcomes if isinstance(value, dict)]
    [duplicate] = [value for value in outcomes if isinstance(value, ActionableError)]
    second_id = second.handoff_id(predecessor, 2)
    assert retry["attempt"] == 2 and second_id in duplicate.message

    async def unexpected_start(_params):
        pytest.fail("起動結果の照会が再試行を起動した")

    async def status(request_id):
        query = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
        return (await second.call("owner", query, unexpected_start)).structured_content["request_status"]

    assert await status(first_id) == "failed"
    assert await status(second_id) == "pending"
    await second.update_handoff(
        predecessor, {**retry, "state": "failed", "diagnostics": [service_start_requests.HANDOFF_FAILED]}
    )
    with pytest.raises(ActionableError, match="受付済み"):
        await second.reserve_handoff("owner", predecessor, str(tmp_path), retry_failed=first_id)
    assert await status(second_id) == "failed"


@pytest.mark.asyncio
async def test_general_start_submit_still_rejects_handoff(tmp_path):
    requests = service_start_requests.StartRequests(tmp_path, "live")
    submit = CallToolRequestParams(
        name="start_submit",
        arguments={"request_id": str(uuid.uuid4()), "arguments": {"handoff_from": "old-session"}},
    )

    async def unexpected_start(_params):
        pytest.fail("引き継ぎが新規受付を通過した")

    with pytest.raises(ActionableError, match="新規start"):
        await requests.call("owner", submit, unexpected_start)
    assert await requests.read_handoff("owner", "old-session") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, False])
async def test_lost_start_receipt_can_be_queried_without_second_start(tmp_path, monkeypatch, started):
    monkeypatch.setattr(service_start_requests, "process_alive", lambda process: process == "process")
    requests = service_start_requests.StartRequests(tmp_path, "process")
    release = asyncio.Event()
    entered = asyncio.Event()
    count = 0

    async def start(params):
        nonlocal count
        assert params.name == "start"
        assert params.arguments == {"cwd": str(tmp_path), "mode": "explore", "prompt": "調査"}
        count += 1
        entered.set()
        await release.wait()
        if started:
            return CallToolResult(content=[], structured_content={"session_id": "child", "root_session_id": "root"})
        return CallToolResult(content=[TextContent(type="text", text="起動しませんでした")], is_error=True)

    request_id = str(uuid.uuid4())
    query = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
    arguments = {"cwd": str(tmp_path), "mode": "explore", "prompt": "調査"}
    submit = CallToolRequestParams(name="start_submit", arguments={"request_id": request_id, "arguments": arguments})
    acknowledge = asyncio.Event()

    async def delayed_reserve(function, *args):
        if function.__name__ == "_reserve":
            await acknowledge.wait()
        return function(*args)

    monkeypatch.setattr(service_start_requests, "run_file_operation", delayed_reserve)
    receipt = asyncio.create_task(requests.call("owner", submit, start))
    await asyncio.sleep(0)
    receipt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receipt
    try:
        acknowledge.set()
        await asyncio.wait_for(entered.wait(), timeout=1)
        reconnected = service_start_requests.StartRequests(tmp_path, "next-process")
        pending = (await reconnected.call("owner", query, start)).structured_content
        assert pending == {"request_id": request_id, "request_status": "pending", "cwd": str(tmp_path)}
        assert (await reconnected.call("owner", submit, start)).structured_content == pending
        other = (await reconnected.call("other", query, start)).structured_content
        assert other == {"request_id": request_id, "request_status": "not_found"}
        with pytest.raises(ActionableError, match="利用できません"):
            await reconnected.call("other", submit, start)
        modified = submit.model_copy(
            update={"arguments": {"request_id": request_id, "arguments": {**arguments, "prompt": "別の依頼"}}}
        )
        with pytest.raises(ActionableError, match="異なる入力"):
            await reconnected.call("owner", modified, start)
        release.set()
        await asyncio.gather(*requests.tasks)
        result = (await reconnected.call("owner", query, start)).structured_content
        assert result is not None
        assert count == 1
        if started:
            assert result["request_status"] == "started"
            assert result["session_id"] == "child"
            assert result["root_session_id"] == "root"
        else:
            assert result["request_status"] == "failed"
            assert result["diagnostics"] == ["起動しませんでした"]
    finally:
        await requests.close()


@pytest.mark.asyncio
async def test_successor_of_a_handed_off_launcher_may_hand_off_its_children(tmp_path):
    requests = service_start_requests.StartRequests(tmp_path, "live")
    first, second, third = (str(uuid.uuid4()) for _ in range(3))

    async def hand_off(predecessor: str, successor: str, *, state: str = "started", attempt: int = 1) -> None:
        record = {"owner": "root", "state": state, "attempt": attempt}
        if state == "started":
            record["result"] = {"session_id": successor, "status": "running"}
        if attempt > 1:
            await requests.update_handoff(predecessor, {"owner": "root", "state": "failed", "attempt": attempt})
            path = requests.directory / requests.handoff_id(predecessor, attempt)
            path.write_text(json.dumps(record))
        else:
            await requests.update_handoff(predecessor, record)

    unrelated = str(uuid.uuid4())
    assert not await requests.succeeds(first, second)
    await hand_off(first, second)
    assert await requests.succeeds(first, second)
    assert not await requests.succeeds(first, unrelated)
    assert not await requests.succeeds(None, second)
    await hand_off(second, third, attempt=2)
    assert await requests.succeeds(first, third)
    pending = str(uuid.uuid4())
    await hand_off(third, pending, state="pending")
    assert not await requests.succeeds(first, pending)
    await hand_off(third, first)
    assert not await requests.succeeds(first, unrelated)
