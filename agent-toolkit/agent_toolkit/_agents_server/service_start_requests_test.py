import asyncio
import threading
import uuid
from typing import TYPE_CHECKING

import pytest
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import manager_start, service_start_requests, service_types, session_errors, session_handoff
from agent_toolkit._common import session_registry
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.agents_server_support import _complete, _manager_with_fake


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
    await first.update_handoff(predecessor, service_types.failed(record, [service_start_requests.HANDOFF_FAILED]))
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
    await second.update_handoff(predecessor, service_types.failed(retry, [service_start_requests.HANDOFF_FAILED]))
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


@pytest.mark.parametrize(
    ("arguments", "accepted"),
    [
        ({"handoff_from": "old-session", "prompt": "追加の指示"}, True),
        ({"handoff_from": "old-session", "label": "別名"}, False),
    ],
)
@pytest.mark.asyncio
async def test_handoff_submit_accepts_only_an_additional_instruction(tmp_path, monkeypatch, arguments, accepted):
    monkeypatch.setattr(service_start_requests, "process_alive", lambda process: process == "live")
    requests = service_start_requests.StartRequests(tmp_path, "live")
    submit = CallToolRequestParams(
        name="start_submit", arguments={"request_id": requests.handoff_id("old-session"), "arguments": arguments}
    )
    received = []

    async def start(params):
        received.append(params.arguments)
        record = await requests.reserve_handoff("owner", "old-session", str(tmp_path))
        result: service_types.StartResult = {"session_id": "new-session", "status": "running"}
        await requests.update_handoff("old-session", service_types.started(record, result))
        return CallToolResult(content=[], structured_content=dict(result))

    if not accepted:
        with pytest.raises(ActionableError, match="handoff_from"):
            await requests.call("owner", submit, start)
        assert received == []
        return
    await requests.call("owner", submit, start)
    await asyncio.gather(*list(requests.tasks))
    assert received == [arguments]


@pytest.mark.asyncio
async def test_handoff_submit_answers_once_the_record_is_reserved_and_the_launch_continues(tmp_path, monkeypatch):
    """引き継ぎの非同期受付は、前任ごとの記録の予約で応答し、後任の起動の完了を待たない。  pyfltr: allow-comment"""
    monkeypatch.setattr(service_start_requests, "process_alive", lambda process: process == "live")
    requests = service_start_requests.StartRequests(tmp_path, "live")
    request_id = requests.handoff_id("old-session")
    submit = CallToolRequestParams(
        name="start_submit", arguments={"request_id": request_id, "arguments": {"handoff_from": "old-session"}}
    )
    release = asyncio.Event()
    starts = 0

    async def start(params):
        nonlocal starts
        assert params.name == "start" and params.arguments == {"handoff_from": "old-session"}
        starts += 1
        record = await requests.reserve_handoff("owner", "old-session", str(tmp_path))
        await release.wait()
        result: service_types.StartResult = {"session_id": "new-session", "status": "running"}
        await requests.update_handoff("old-session", service_types.started(record, result))
        return CallToolResult(content=[], structured_content=dict(result))

    async def state():
        query = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
        return (await requests.call("owner", query, start)).structured_content

    accepted = await requests.call("owner", submit, start)
    assert accepted.structured_content["request_status"] == "pending"
    again = await requests.call("owner", submit, start)
    assert again.structured_content["request_status"] == "pending" and starts == 1
    release.set()
    await asyncio.gather(*list(requests.tasks))
    assert (await state())["session_id"] == "new-session"


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("extraction", ["held", "failed"])
async def test_handoff_submit_answers_before_the_predecessor_conversation_is_extracted(tmp_path, monkeypatch, extraction):
    """実物の引き継ぎで、会話抽出の保留中に受付が返り、抽出の失敗は同じ要求IDの未起動の失敗になる。  pyfltr: allow-comment"""
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: True)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    entered, release = threading.Event(), threading.Event()

    def extract(predecessor, **_kwargs):
        entered.set()
        if extraction == "failed":
            raise ActionableError("前任の会話抽出が失敗しました", next_action="抽出が成立してから再発行する")
        assert release.wait(), "抽出の保留が解けない"
        return predecessor.prompt

    monkeypatch.setattr(session_handoff, "prepare_prompt", extract)
    async with _manager_with_fake("codex") as (manager, backend):
        started = await manager.start("execute", "元の作業", str(tmp_path))
        predecessor = started["session_id"]
        _complete(manager.sessions[predecessor], message="残作業")
        requests = service_start_requests.StartRequests(tmp_path / "server", "live")
        record: service_types.Pending

        async def reserve(cwd):
            nonlocal record
            record = await requests.reserve_handoff("owner", predecessor, cwd)

        async def finish(response):
            if response["status"] == "failed":
                failed = service_types.failed(record, service_start_requests.handoff_failure_diagnostics(response))
            else:
                failed = service_types.started(record, {"session_id": response["session_id"]})
            await requests.update_handoff(predecessor, failed)

        async def start(params):
            return await manager.start_handoff(params.arguments["handoff_from"])

        async def status():
            query = CallToolRequestParams(name="start_status", arguments={"request_id": requests.handoff_id(predecessor)})
            return (await requests.call("owner", query, start)).structured_content

        submit = CallToolRequestParams(
            name="start_submit",
            arguments={"request_id": requests.handoff_id(predecessor), "arguments": {"handoff_from": predecessor}},
        )
        launched = len(backend.start_calls)
        with manager_start.HANDOFF_RESERVE.set(reserve), manager_start.HANDOFF_FINISH.set(finish):
            accepted = await requests.call("owner", submit, start)
        assert accepted.structured_content["request_status"] in {"pending", "failed"}
        if extraction == "held":
            # 抽出が終わっていない間に受付が返り、後任はまだ起動していない。  # pyfltr: allow-comment
            assert await asyncio.to_thread(entered.wait, 5) and not release.is_set()
            assert accepted.structured_content["request_status"] == "pending"
            assert len(backend.start_calls) == launched
            release.set()
        await asyncio.gather(*list(requests.tasks))
        settled = await status()
        if extraction == "held":
            assert settled["request_status"] == "started" and len(backend.start_calls) == launched + 1
        else:
            assert settled["request_status"] == "failed" and len(backend.start_calls) == launched
            headline, reason = settled["diagnostics"]
            assert headline == service_start_requests.HANDOFF_FAILED
            assert "stage=" in reason and "前任の会話抽出が失敗しました" in reason


@pytest.mark.asyncio
async def test_handoff_submit_refused_before_the_reservation_returns_the_error(tmp_path):
    requests = service_start_requests.StartRequests(tmp_path, "live")
    submit = CallToolRequestParams(
        name="start_submit",
        arguments={"request_id": requests.handoff_id("old-session"), "arguments": {"handoff_from": "old-session"}},
    )

    async def refused(_params):
        raise ActionableError("前任を起動した会話と一致せず、引き継ぎは未受付です", next_action="所有会話から起動する")

    with pytest.raises(ActionableError, match="未受付"):
        await requests.call("owner", submit, refused)
    other = CallToolRequestParams(
        name="start_submit",
        arguments={"request_id": requests.handoff_id("another"), "arguments": {"handoff_from": "old-session"}},
    )
    with pytest.raises(ActionableError, match="だけを渡す"):
        await requests.call("owner", other, refused)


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
        return service_start_requests.pre_start_failure(ValueError("起動しませんでした"), stage="caller_scope")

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


@pytest.mark.asyncio
async def test_successor_of_a_handed_off_launcher_may_hand_off_its_children(tmp_path, monkeypatch):
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: True)
    requests = service_start_requests.StartRequests(tmp_path, "live")
    first, second, third, unrelated = (str(uuid.uuid4()) for _ in range(4))

    async def start(predecessor: str, successor: str) -> None:
        record = await requests.reserve_handoff("root", predecessor, str(tmp_path))
        await requests.update_handoff(
            predecessor, service_types.started(record, {"session_id": successor, "status": "running"})
        )

    assert not await requests.succeeds(first, second)
    await start(first, second)
    assert await requests.succeeds(first, second)
    assert not await requests.succeeds(first, unrelated)
    assert not await requests.succeeds(None, second)

    failed = await requests.reserve_handoff("root", second, str(tmp_path))
    await requests.update_handoff(second, service_types.failed(failed, []))
    assert not await requests.succeeds(first, third)
    retried = await requests.reserve_handoff(
        "root", second, str(tmp_path), retry_failed=requests.handoff_id(second, failed.get("attempt", 1))
    )
    assert not await requests.succeeds(first, third)
    await requests.update_handoff(second, service_types.started(retried, {"session_id": third, "status": "running"}))
    assert await requests.succeeds(first, third)

    await start(third, first)
    assert not await requests.succeeds(first, unrelated)
    broken = str(uuid.uuid4())
    (requests.directory / requests.handoff_id(broken)).write_text("[", encoding="utf-8")
    assert not await requests.succeeds(broken, unrelated)
    (requests.directory / requests.handoff_id(broken)).write_text("[]", encoding="utf-8")
    assert not await requests.succeeds(broken, unrelated)


_PREDECESSOR, _CANDIDATE = "01a253c4-0f6e-7c1a-9d2b-3e4f5a6b7c8d", "01a253f8-4643-7810-9350-4fe38dfab698"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidate_status", "expected"),
    [(None, "failed"), ("failed", "failed"), ("running", "started"), ("completed", "started"), ("unregistered", "unknown")],
)
async def test_abandoned_handoff_settles_from_the_candidate_state(tmp_path, monkeypatch, candidate_status, expected):
    """世代交代で起動の処理が打ち切られた引き継ぎを、照会の時に後任の候補の状態で確定する。  pyfltr: allow-comment

    2026-12-08、起動の処理の世代が交代で終わり、`start_status`が`unknown`のまま同じ前任から起動し直せなかった。
    候補が無いか失敗なら同じ前任からの`handoff_retry_failed`を許し、候補が動いていれば二重に起動しない。
    候補の状態を読めない時だけ`unknown`を残す。
    """
    monkeypatch.setattr(service_start_requests, "process_alive", lambda process: process == "new")
    directory = tmp_path / "services" / "agents-server"
    old = service_start_requests.StartRequests(directory, "old")
    new = service_start_requests.StartRequests(directory, "new")
    record = await old.reserve_handoff("owner", _PREDECESSOR, str(tmp_path))
    if candidate_status is not None:
        await old.update_handoff(_PREDECESSOR, {**record, "candidate": _CANDIDATE})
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
        with pytest.raises(ActionableError, match="引き継ぎ済み"):
            await new.reserve_handoff("owner", _PREDECESSOR, str(tmp_path), retry_failed=request_id)
    elif expected == "failed":
        assert settled["diagnostics"][0] == service_start_requests.HANDOFF_FAILED
        if candidate_status == "failed":
            assert _CANDIDATE in settled["diagnostics"][1]
        retry = await new.reserve_handoff("owner", _PREDECESSOR, str(tmp_path), retry_failed=request_id)
        assert retry["attempt"] == 2
    else:
        assert settled["handoff_candidate"] == _CANDIDATE
        with pytest.raises(ActionableError, match="受付済み"):
            await new.reserve_handoff("owner", _PREDECESSOR, str(tmp_path), retry_failed=request_id)


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
async def test_handoff_candidate_carries_the_successor_label_when_recorded(tmp_path):
    """後任の候補を引き継ぎの記録へ書く時点で、前任から引き継ぐlabelが候補に付いている。  pyfltr: allow-comment

    2026-12-08、失敗した候補の記録のlabelが空で、候補を前任にした後任のlabelが`delegate`になった。
    """
    recorded: list[str] = []

    async def record_candidate(candidate):
        if candidate is not None:
            recorded.append(candidate.label)

    async with _manager_with_fake("codex") as (manager, _backend):
        token = manager_start.HANDOFF_CANDIDATE.set(record_candidate)
        try:
            response = await manager.start("execute", "調査", str(tmp_path), label="lane-05-ui-ux-review")
        finally:
            manager_start.HANDOFF_CANDIDATE.reset(token)
    assert response["label"] == "lane-05-ui-ux-review"
    # pyfltr: allow-comment 候補の巡回で前の候補が失敗すると複数件記録されるため、件数に依らず全ての候補のlabelを確かめる。
    assert recorded and set(recorded) == {"lane-05-ui-ux-review"}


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
