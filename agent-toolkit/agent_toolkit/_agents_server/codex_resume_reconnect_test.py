"""終了済みCodex担当の保持接続が失効していた時の再開を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import Callable
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import codex as subject
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import responses, state
from agent_toolkit._agents_server.codex_protocol import AppServerError, RequestNotSentError, TurnStartNotSentError
from agent_toolkit._common import delivery_diagnostic, state_paths
from agent_toolkit._testing.agents_server_support import FakeCodexClient, install_backend
from agent_toolkit._testing.helpers import delivery_payload

pytestmark = pytest.mark.usefixtures("codex_stable_plugin_roots", "agents_server_isolation")

_SESSION = "thread-saved"


class _StaleClient(FakeCodexClient):
    """閉じたことを示さないまま、書き込む前の検査で失敗する保持接続。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        super().__init__()
        self.attempted: list[str] = []

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_sent: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        del params, on_sent
        self.attempted.append(method)
        raise RequestNotSentError("Codex App Server is not running")


class _LostAfterSendClient(FakeCodexClient):
    """`turn/start`を送出した後に応答を失う接続。  pyfltr: allow-comment"""

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_sent: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if method == "turn/start":
            self.requests.append((method, params or {}))
            if on_sent is not None:
                on_sent()
            raise AppServerError("turn/start response lost")
        return await super().request(method, params, on_sent=on_sent)


async def _resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    held: FakeCodexClient,
    fresh: list[FakeCodexClient],
    *,
    delivery_id: str | None = None,
    retained: bool = False,
) -> tuple[server_manager.AgentsServerManager, dict[str, Any]]:
    assert pathlib.Path.home().is_relative_to(tmp_path) and state_paths.state_dir().is_relative_to(tmp_path)
    manager = server_manager.AgentsServerManager()
    await manager.__aenter__()
    backend = subject.AppServerManager(manager.sessions, manager._condition)
    await backend.__aenter__()
    supplied = list(fresh)

    async def ensure_client(*_args: Any, **_kwargs: Any) -> FakeCodexClient:
        return supplied.pop(0)

    monkeypatch.setattr(backend, "_ensure_client", ensure_client)
    install_backend(manager, "codex", backend)
    backend._clients[_SESSION] = cast(Any, held)
    if retained:
        session = state.SessionState(_SESSION, str(tmp_path), model="gpt-test", effort="high", engine="codex")
        session.record_turn_started("prior-turn")
        session.record_turn_completed()
        session.status = "completed"
        assert session.turn_start_sent
        manager.sessions[_SESSION] = session
    else:
        manager.expired_sessions[_SESSION] = state.SessionResumeState(
            session_id=_SESSION, cwd=str(tmp_path), model="gpt-test", effort="high", engine="codex"
        )
    response = await manager.send_message(_SESSION, "保存開始", delivery_id=delivery_id)
    return manager, response


def _delivered(client: FakeCodexClient) -> list[str]:
    turn_starts = [params for method, params in client.requests if method == "turn/start"]
    return [delivery_payload(item["text"]) for params in turn_starts for item in params["input"]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_retained_session_preserves_unsent_turn_start_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    client = FakeCodexClient()
    request = client.request

    async def reject_turn_start(method, params=None, **kwargs):
        if method == "turn/start":
            raise TurnStartNotSentError("送出前の拒否")
        return await request(method, params, **kwargs)

    monkeypatch.setattr(client, "request", reject_turn_start)
    manager, response = await _resume(monkeypatch, tmp_path, client, [], delivery_id="save-1", retained=True)
    try:
        public = responses.public_send_message_response(response)
        receipt = manager._deliveries().receipt(_SESSION, "save-1")
        assert receipt == public["delivery_evidence"]
        assert receipt is not None and (receipt["mark"], receipt["stage"]) == ("not_delivered", "before_send")
        assert receipt["reason"] and public["next_action"] == receipt["next_action"]
        assert _delivered(client) == []
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [False, True], ids=["released", "retained"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_stale_held_connection_is_replaced_and_the_instruction_arrives_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, retained: bool
) -> None:
    """保持接続が送出前に失敗した時は、新しい接続で同じ会話を再開し、指示を1回だけ届ける。  pyfltr: allow-comment"""
    held, fresh = _StaleClient(), FakeCodexClient()
    manager, response = await _resume(monkeypatch, tmp_path, held, [fresh], delivery_id="save-1", retained=retained)
    try:
        assert response["delivery"] == "reply_started"
        assert held.requests == [] and held.attempted and held.closed
        assert [params["threadId"] for method, params in fresh.requests if method == "thread/resume"] == [_SESSION]
        assert _delivered(fresh) == ["保存開始"]
        again = await manager.send_message(_SESSION, "保存開始", delivery_id="save-1")
        assert again["delivery"] == "reply_duplicate"
        assert _delivered(fresh) == ["保存開始"]
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_reconnect_failure_before_send_allows_a_resend_with_the_same_delivery_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """やり直した接続も送出前に失敗した時は1回だけで止め、未配送として同じ配送IDの再送を受け付ける。  pyfltr: allow-comment"""
    held, retry, recovered = _StaleClient(), _StaleClient(), FakeCodexClient()
    manager, response = await _resume(monkeypatch, tmp_path, held, [retry, recovered], delivery_id="save-1")
    try:
        assert response["delivery"] == "reply_failed"
        assert held.requests == [] and retry.requests == []
        error = manager.sessions[_SESSION].error
        assert isinstance(error, dict)
        assert (error["exceptionType"], error["requestNotSent"]) == ("RequestNotSentError", True)
        public = responses.public_send_message_response(response)
        receipt = manager._deliveries().receipt(_SESSION, "save-1")
        assert receipt == public["delivery_evidence"]
        assert receipt is not None and (receipt["mark"], receipt["stage"]) == ("not_delivered", "before_send")
        assert receipt["reason"] and public["next_action"] == receipt["next_action"]
        assert recovered.requests == []
        resent = await manager.send_message(_SESSION, "保存開始", delivery_id="save-1")
        assert resent["delivery"] == "reply_started"
        assert _delivered(recovered) == ["保存開始"]
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_response_lost_after_send_is_not_retried_or_resent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """送出後に応答を失った時は接続を作り直さず、結果不明として同じ配送IDの再送を止める。  pyfltr: allow-comment"""
    held = _LostAfterSendClient()
    manager, response = await _resume(monkeypatch, tmp_path, held, [], delivery_id="save-1")
    try:
        assert response["delivery"] == "reply_ambiguous"
        assert response["delivery_evidence"]["stage"] == "after_send"
        assert _delivered(held) == ["保存開始"]
        again = await manager.send_message(_SESSION, "保存開始", delivery_id="save-1")
        assert again["delivery"] == "reply_ambiguous"
        assert _delivered(held) == ["保存開始"]
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "fixture-provider"])
@pytest.mark.parametrize("followup", [False, True], ids=["initial", "followup"])
async def test_delivery_diagnostic_is_for_followups_on_either_provider(
    tmp_path: pathlib.Path, provider: str, followup: bool
) -> None:
    assert pathlib.Path.home().is_relative_to(tmp_path) and state_paths.state_dir().is_relative_to(tmp_path)
    session = state.SessionState(
        _SESSION, str(tmp_path), engine="codex", codex_model_provider=provider, codex_subscription_provider="openai"
    )
    async with subject.AppServerManager({}, asyncio.Condition()) as backend:
        await backend._mark_failed(session, RequestNotSentError("送出前の診断本文"), followup=followup)
    expected = {"exceptionType": "RequestNotSentError", "requestNotSent": True}
    assert delivery_diagnostic.from_error(session.error) == (expected if followup else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [False, True], ids=["released", "retained"])
@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("stage", ["thread/resume", "acquire_client"])
async def test_resume_failure_before_turn_is_logged_and_not_delivered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, retained: bool, caplog: pytest.LogCaptureFixture, stage: str
) -> None:
    client = FakeCodexClient()

    request = client.request

    async def reject_resume(method, params=None, **kwargs):
        if method == "thread/resume":
            raise RuntimeError("再開失敗")
        return await request(method, params, **kwargs)

    async def reject_acquisition(*args, **kwargs):
        raise RuntimeError("再開失敗")

    if stage == "acquire_client":
        monkeypatch.setattr(subject.AppServerManager, "_acquire_owned_client", reject_acquisition)
    else:
        monkeypatch.setattr(client, "request", reject_resume)
    manager, response = await _resume(monkeypatch, tmp_path, client, [], delivery_id="wake-1", retained=retained)
    try:
        assert response["delivery"] == "reply_failed"
        receipt = manager._deliveries().receipt(_SESSION, "wake-1")
        assert receipt is not None and (receipt["mark"], receipt["stage"]) == ("not_delivered", "before_send")
        assert f"{stage}: RuntimeError: 再開失敗" in receipt["reason"]
        assert any(
            record.levelname == "WARNING" and all(item in record.message for item in (_SESSION, "wake-1", receipt["reason"]))
            for record in caplog.records
        )
    finally:
        await manager.close()
