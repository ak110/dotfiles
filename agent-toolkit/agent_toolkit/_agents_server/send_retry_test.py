import asyncio
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import send_retry
from agent_toolkit._common import function_hook_requests, send_misdetection, session_state
from agent_toolkit._common.next_action import ActionableError


@pytest.mark.asyncio
@pytest.mark.parametrize("check", sorted(send_misdetection.RETRY))
@pytest.mark.parametrize(("first_claimed", "second_claimed"), [(True, False), (False, True), (True, True), (False, False)])
async def test_one_ui_success_per_rejection(tmp_path, monkeypatch, check, first_claimed, second_claimed):
    sid, body = "retry-case", "同じ本文"
    request = AsyncMock(return_value={"ok": True})
    assert send_misdetection.remember_rejection(sid, check, body, "original-call")

    async def deliver(claimed):
        return await send_retry.deliver(request, {"message": body}, sid, {check} if claimed else set(), body)

    request.side_effect = ActionableError("配置できなかった", next_action="原稿を保持する")
    request.side_effect.__cause__ = function_hook_requests.HookRequestRejected("配置不可", not_delivered=True)
    with pytest.raises(ActionableError):
        await deliver(first_claimed)
    request.side_effect = None
    _, sources = await deliver(first_claimed)
    assert sources == {check: "original-call"}
    with pytest.raises(ValueError, match="未送達記録を確認できない"):
        await deliver(second_claimed)
    assert request.await_count == 2
    assert send_misdetection.remember_rejection(sid, check, body, "new-call")
    _, sources = await deliver(second_claimed)
    assert sources == {check: "new-call"}
    assert request.await_count == 3


@pytest.mark.parametrize("first_failed", [False, True])
@pytest.mark.asyncio
async def test_old_response_cannot_finish_new_reservation(first_failed):
    sid, body, check = "overlap", "同じ本文", "response-language"
    started = asyncio.Event()
    release = asyncio.Event()

    async def deliver(request):
        return await send_retry.deliver(request, {"message": body}, sid, {check}, body)

    async def first_request(_name, _inputs):
        started.set()
        await release.wait()
        if first_failed:
            raise ActionableError("未送達", next_action="再試行") from function_hook_requests.HookRequestRejected(
                "配置不可", not_delivered=True
            )
        return {"ok": True}

    async def first_delivery():
        if first_failed:
            with pytest.raises(ActionableError, match="未送達"):
                await deliver(first_request)
        else:
            await deliver(first_request)

    async def second_request(_name, _inputs):
        release.set()
        await first
        with pytest.raises(ValueError, match="未送達記録を確認できない"):
            await deliver(AsyncMock())
        raise ActionableError("未送達", next_action="再試行") from function_hook_requests.HookRequestRejected(
            "配置不可", not_delivered=True
        )

    assert send_misdetection.remember_rejection(sid, check, body, "call")
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(first_delivery())
        await started.wait()
        assert send_misdetection.remember_rejection(sid, check, body, "call")
        with pytest.raises(ActionableError, match="未送達"):
            await deliver(second_request)
    _, sources = await deliver(AsyncMock(return_value={"ok": True}))
    assert sources == {check: "call"}


@pytest.mark.asyncio
async def test_initial_delivery_does_not_need_state_write(tmp_path, monkeypatch):

    state_parent = tmp_path / "not-directory"
    state_parent.write_text("検証用", encoding="utf-8")
    monkeypatch.setattr(
        session_state, "state_path", lambda _sid, *, state_root=None: (state_root or state_parent) / "state.json"
    )
    body = "用語集を更新した。"
    request = AsyncMock(return_value={"ok": True})
    result, sources = await send_retry.deliver(request, {"message": body}, "initial-case", set(), body)
    assert result == {"ok": True} and not sources
    request.assert_awaited_once_with("send_to_user", {"message": body})


@pytest.mark.asyncio
async def test_independent_delivery_after_timeout(tmp_path, monkeypatch):
    body = "確認した。"
    request = AsyncMock(side_effect=[TimeoutError("表示結果不明"), {"ok": True}])
    with pytest.raises(TimeoutError):
        await send_retry.deliver(request, {"message": body}, "ordinary-case", set(), body)
    result, sources = await send_retry.deliver(request, {"message": body}, "ordinary-case", set(), body)
    assert result == {"ok": True} and not sources
    assert request.await_count == 2


@pytest.mark.asyncio
async def test_rejected_delivery_with_unknown_result_is_not_replayed(tmp_path, monkeypatch):
    sid, body = "known-case", "同じ本文"
    assert send_misdetection.remember_rejection(sid, "response-language", body, "call")
    unknown = ActionableError("表示結果不明", next_action="表示の有無を先に確かめる")
    unknown.__cause__ = TimeoutError("modから応答なし")
    request = AsyncMock(side_effect=unknown)
    with pytest.raises(ActionableError):
        await send_retry.deliver(request, {"message": body}, sid, set(), body)
    with pytest.raises(ValueError, match="未送達記録を確認できない"):
        await send_retry.deliver(request, {"message": body}, sid, {"response-language"}, body)
    request.assert_awaited_once()
    assert send_misdetection.remember_rejection(sid, "response-language", body, "new-call")
    request.side_effect = None
    request.return_value = {"ok": True}
    result, sources = await send_retry.deliver(request, {"message": body}, sid, {"response-language"}, body)
    assert result == {"ok": True} and sources == {"response-language": "new-call"}


@pytest.mark.asyncio
async def test_known_rejection_cannot_be_retried_without_state_write(tmp_path, monkeypatch):
    sid, body = "write-failure-case", "同じ本文"
    assert send_misdetection.remember_rejection(sid, "response-language", body, "call")
    monkeypatch.setattr(session_state, "update_state", lambda *_args: False)
    request = AsyncMock()
    with pytest.raises(ActionableError, match="未送達記録を更新できない"):
        await send_retry.deliver(request, {"message": body}, sid, set(), body)
    request.assert_not_awaited()
