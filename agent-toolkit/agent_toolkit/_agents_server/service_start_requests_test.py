import asyncio
import json
import uuid
from typing import TYPE_CHECKING

import pytest
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import service_start_requests, service_types, session_errors
from agent_toolkit._common import session_registry
from agent_toolkit._common.next_action import ActionableError


@pytest.mark.asyncio
@pytest.mark.parametrize("by_predecessor", [False, True])
async def test_general_start_submit_still_rejects_handoff(tmp_path, by_predecessor):
    requests = service_start_requests.StartRequests(tmp_path, "live")
    submit = CallToolRequestParams(
        name="start_submit",
        arguments={
            "request_id": requests.handoff_id("old-session") if by_predecessor else str(uuid.uuid4()),
            "arguments": {"handoff_from": "old-session"},
        },
    )

    async def unexpected_start(_params):
        pytest.fail("引き継ぎが新規受付を通過した")

    with pytest.raises(ActionableError, match="新規start"):
        await requests.call("owner", submit, unexpected_start)
    assert not list(tmp_path.rglob("handoff-*"))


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
            return CallToolResult(
                content=[], structured_content={"session_id": "child", "status": "running", "root_session_id": "root"}
            )
        error = ValueError("起動しませんでした")
        session_errors.mark_start_not_created(error, "caller_scope")
        raise error

    request_id = str(uuid.uuid4())
    query = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
    arguments = {"cwd": str(tmp_path), "mode": "explore", "prompt": "調査"}
    submit = CallToolRequestParams(name="start_submit", arguments={"request_id": request_id, "arguments": arguments})
    acknowledge = asyncio.Event()

    async def delayed_reserve(function, *args, **kwargs):
        if function.__name__ == "_reserve":
            await acknowledge.wait()
        return function(*args, **kwargs)

    monkeypatch.setattr(service_start_requests, "run_file_operation", delayed_reserve)
    receipt = asyncio.create_task(requests.call("owner", submit, start))
    await asyncio.sleep(0)
    receipt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receipt
    try:
        acknowledge.set()
        await entered.wait()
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
            assert "status" not in result and "`show`" in result["next_action"]
        else:
            assert result["request_status"] == "failed"
            assert "stage=caller_scope" in result["diagnostics"][0]
    finally:
        await requests.close()


@pytest.mark.asyncio
async def test_closed_admission_keeps_an_accepted_request_but_does_not_reserve_another(tmp_path):
    requests = service_start_requests.StartRequests(tmp_path, "live")
    start_called = asyncio.Event()
    request_id = str(uuid.uuid4())
    submit = CallToolRequestParams(
        name="start_submit", arguments={"request_id": request_id, "arguments": {"cwd": str(tmp_path)}}
    )

    async def start(_params):
        assert not start_called.is_set()
        start_called.set()
        return CallToolResult(content=[], structured_content={"session_id": "child"})

    def refuse():
        raise ActionableError("新規受付を停止しています", next_action="現在の受付先から起動する")

    try:
        await requests.call("owner", submit, start)
        await asyncio.gather(*requests.tasks)
        assert start_called.is_set()
        replay = await requests.call("owner", submit, start, admit=refuse)
        assert replay.structured_content["request_status"] == "started"
        new_id = str(uuid.uuid4())
        new = submit.model_copy(update={"arguments": {"request_id": new_id, "arguments": {"cwd": str(tmp_path)}}})
        with pytest.raises(ActionableError, match="新規受付を停止"):
            await requests.call("owner", new, start, admit=refuse)
        query = CallToolRequestParams(name="start_status", arguments={"request_id": new_id})
        assert (await requests.call("owner", query, start, admit=refuse)).structured_content["request_status"] == "not_found"
    finally:
        await requests.close()


_PREDECESSOR, _CANDIDATE = "01a253c4-0f6e-7c1a-9d2b-3e4f5a6b7c8d", "01a253f8-4643-7810-9350-4fe38dfab698"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidate_status", "expected"),
    [(None, "failed"), ("failed", "failed"), ("running", "started"), ("completed", "started"), ("unregistered", "unknown")],
)
async def test_abandoned_handoff_settles_from_the_candidate_state(tmp_path, monkeypatch, candidate_status, expected):
    """古い版の管理サービスが途中で残した引き継ぎを、照会の時に後任の候補の状態で確定する。  pyfltr: allow-comment

    2026-12-08、起動の処理の世代が交代で終わり、`start_status`が`unknown`のまま同じ前任から起動し直せなかった。
    候補の状態を読めない時だけ`unknown`を残す。
    """
    monkeypatch.setattr(service_start_requests, "process_alive", lambda process: process == "new")
    directory = tmp_path / "services" / "agents-server"
    new = service_start_requests.StartRequests(directory, "new")
    record = {"owner": "owner", "digest": "handoff", "process": "old", "state": "pending", "cwd": str(tmp_path), "attempt": 1}
    if candidate_status is not None:
        record["candidate"] = _CANDIDATE
    new.directory.mkdir(parents=True)
    (new.directory / new.handoff_id(_PREDECESSOR)).write_text(json.dumps(record), encoding="utf-8")
    if candidate_status not in {None, "unregistered"}:
        session_registry.publish(
            _CANDIDATE,
            state=session_registry.PublicationState.from_status(
                candidate_status, result_available=candidate_status != "running"
            ),
            cwd=str(tmp_path),
            turn_seq=1,
            state_root=tmp_path,
        )
    request_id = new.handoff_id(_PREDECESSOR)

    async def unexpected_start(_params):
        pytest.fail("照会が起動を実行した")

    async def status(request):
        query = CallToolRequestParams(name="start_status", arguments={"request_id": request})
        return (await new.call("owner", query, unexpected_start)).structured_content

    settled = await status(request_id)
    assert settled["request_status"] == expected
    assert (await status(request_id)) == settled
    if expected == "started":
        assert settled["session_id"] == _CANDIDATE
    elif expected == "failed":
        assert settled["diagnostics"][0] == service_start_requests.HANDOFF_FAILED
        if candidate_status == "failed":
            assert _CANDIDATE in settled["diagnostics"][1]
    else:
        assert settled["handoff_candidate"] == _CANDIDATE


def _marked_before_creation() -> Exception:
    error = ValueError("Codexの利用可能な接続がありません")
    session_errors.mark_start_not_created(error, "candidate_preparation")
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_state", "expected_diagnostic"),
    [
        (_marked_before_creation, "failed", "stage=candidate_preparation (ValueError): ValueError: Codexの利用可能な接続"),
        (lambda: RuntimeError("作成後の失敗"), "unknown", "RuntimeError: 作成後の失敗"),
        (
            lambda: CallToolResult(content=[TextContent(type="text", text="誤り応答の本文")], is_error=True),
            "unknown",
            "誤り応答の本文",
        ),
    ],
)
async def test_start_failure_keeps_the_reason_and_fails_only_before_creation(
    tmp_path, monkeypatch, outcome, expected_state, expected_diagnostic
):
    """作成前の印がある例外だけを`failed`にし、どの失敗も理由を`diagnostics`に残す。  pyfltr: allow-comment"""
    monkeypatch.setattr(service_start_requests, "process_alive", lambda process: process == "process")
    requests = service_start_requests.StartRequests(tmp_path, "process")

    async def start(_params):
        value = outcome()
        if isinstance(value, Exception):
            raise value
        return value

    request_id = str(uuid.uuid4())
    arguments = {"cwd": str(tmp_path), "mode": "explore", "prompt": "調査"}
    submit = CallToolRequestParams(name="start_submit", arguments={"request_id": request_id, "arguments": arguments})
    query = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
    try:
        await requests.call("owner", submit, start)
        await asyncio.gather(*requests.tasks, return_exceptions=True)
        result = (await requests.call("owner", query, start)).structured_content
    finally:
        await requests.close()
    assert result["request_status"] == expected_state
    assert result["diagnostics"][0].startswith(expected_diagnostic)


if TYPE_CHECKING:

    def _check_start_record(attempt: service_types.Pending) -> None:
        service_types.started(attempt, {"session_id": "successor"})
        service_types.failed(attempt, ["error"])
        service_types.unknown(attempt)
        service_types.Failed(owner="parent", digest="handoff", process="p", cwd=".", state="failed")  # ty: ignore[missing-typed-dict-key]
        attempt["state"] = "unexpected"  # ty: ignore[invalid-assignment]
        service_types.GenerationTarget(generation="g", endpoint="e", process="p")
        service_types.GenerationTarget(generation="g", endpoint="e")  # ty: ignore[missing-typed-dict-key]
