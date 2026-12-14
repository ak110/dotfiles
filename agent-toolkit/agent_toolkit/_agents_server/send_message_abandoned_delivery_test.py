"""追送の呼び出し元が再開の途中で去った時の配送管理表の確定を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit._agents_server import codex as subject
from agent_toolkit._agents_server import delivery_records, state
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.codex_protocol import AppServerError
from agent_toolkit._common import state_paths
from agent_toolkit._testing.agents_server_support import FakeCodexClient, install_backend
from agent_toolkit._testing.helpers import delivery_payload

pytestmark = pytest.mark.usefixtures("codex_stable_plugin_roots", "agents_server_isolation")

_SESSION = "thread-saved"
_DELIVERY = "save-1"


@pytest.mark.asyncio
async def test_caller_leaving_at_cleanup_does_not_withdraw_an_accepted_ticket(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = state.ResumePrompt("保存開始")
    ticket = pending.initial_ticket
    observed: list[str] = []
    pending.watch(ticket, observed.append)
    gather = asyncio.gather

    def cancel_at_cleanup(*tasks, **kwargs):
        pending.cancel(ticket)
        return gather(*tasks, **kwargs)

    async def accepted(_prompt: str) -> None:
        pass

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "gather", cancel_at_cleanup)
        await pending.deliver(accepted)
    assert observed == ["delivered"]
    assert pending.delivery == "reply_started"


class _GatedClient(FakeCodexClient):
    """指定した要求を止め、解放の後に受理するか、送出後に応答を失う接続。  pyfltr: allow-comment"""

    def __init__(self, gate: str, *, lose: bool = False) -> None:
        super().__init__()
        self.gate = gate
        self.lose = lose
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_sent: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if method != self.gate:
            return await super().request(method, params, on_sent=on_sent)
        if method == "turn/start":
            self.requests.append((method, params or {}))
            if on_sent is not None:
                on_sent()
        self.reached.set()
        await self.release.wait()
        if method == "turn/start":
            if self.lose:
                raise AppServerError("turn/start response lost")
            self._turn_count += 1
            return {"turn": {"id": f"turn-{self._turn_count}"}}
        return await super().request(method, params, on_sent=on_sent)


def _delivered(client: FakeCodexClient) -> list[str]:
    turn_starts = [params for method, params in client.requests if method == "turn/start"]
    return [delivery_payload(item["text"]) for params in turn_starts for item in params["input"]]


async def _abandon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, client: _GatedClient
) -> server_manager.AgentsServerManager:
    """再開が止まった要求に達した時点で呼び出し元を去らせ、止めた要求を解放して管理表の確定を待つ。  pyfltr: allow-comment"""
    assert pathlib.Path.home().is_relative_to(tmp_path) and state_paths.state_dir().is_relative_to(tmp_path)
    manager = server_manager.AgentsServerManager()
    await manager.__aenter__()
    backend = subject.AppServerManager(manager.sessions, manager._condition)
    await backend.__aenter__()

    async def ensure_client(*_args: Any, **_kwargs: Any) -> FakeCodexClient:
        return client

    monkeypatch.setattr(backend, "_ensure_client", ensure_client)
    install_backend(manager, "codex", backend)
    manager.expired_sessions[_SESSION] = state.SessionResumeState(
        session_id=_SESSION, cwd=str(tmp_path), model="gpt-test", effort="high", engine="codex"
    )
    caller = asyncio.create_task(manager.send_message(_SESSION, "保存開始", delivery_id=_DELIVERY))
    reached = asyncio.ensure_future(client.reached.wait())
    await asyncio.wait({caller, reached}, return_when=asyncio.FIRST_COMPLETED)
    assert reached.done(), caller.result()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    client.release.set()
    while manager._deliveries().known(_SESSION, _DELIVERY) == "reserved":
        await asyncio.sleep(0.01)
    return manager


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_caller_leaving_before_turn_start_settles_not_delivered_and_allows_the_same_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """許可後、turn/startの前に呼び出し元が去った指示は未配送と確定し、同じ配送IDで1回だけ届く。  pyfltr: allow-comment"""
    client = _GatedClient("thread/resume")
    manager = await _abandon(monkeypatch, tmp_path, client)
    try:
        assert manager._deliveries().known(_SESSION, _DELIVERY) == "not_delivered"
        assert manager._deliveries().evidence(_SESSION, _DELIVERY) == {
            "stage": "before_send",
            "reason": "呼び出し元が去った時点で、この指示のturn/startを始めていない",
        }
        assert _delivered(client) == []
        resent = await manager.send_message(_SESSION, "保存開始", delivery_id=_DELIVERY)
        assert resent["delivery"] == "reply_started"
        assert _delivered(client) == ["保存開始"]
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_caller_leaving_after_turn_start_was_sent_keeps_the_resend_on_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """送出後に呼び出し元が去り応答も失った指示は結果不明と確定し、同じ配送IDでも重ねて送らない。  pyfltr: allow-comment"""
    client = _GatedClient("turn/start", lose=True)
    manager = await _abandon(monkeypatch, tmp_path, client)
    try:
        assert manager._deliveries().known(_SESSION, _DELIVERY) == "unconfirmed"
        again = await manager.send_message(_SESSION, "保存開始", delivery_id=_DELIVERY)
        assert again["delivery"] == "reply_ambiguous"
        assert again["delivery_evidence"]["mark"] == "unconfirmed"
        assert again["delivery_evidence"]["stage"] == "after_send"
        assert _delivered(client) == ["保存開始"]
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_caller_leaving_before_an_accepted_turn_start_settles_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """呼び出し元が去った後に受理された指示は受理済みと確定し、同じ配送IDで重ねて送らない。  pyfltr: allow-comment"""
    client = _GatedClient("turn/start")
    manager = await _abandon(monkeypatch, tmp_path, client)
    try:
        assert manager._deliveries().known(_SESSION, _DELIVERY) == "accepted"
        again = await manager.send_message(_SESSION, "保存開始", delivery_id=_DELIVERY)
        assert again["delivery"] == "reply_duplicate"
        assert _delivered(client) == ["保存開始"]
    finally:
        await manager.close()


@pytest.mark.parametrize("delivery", ["steered", "not_delivered", "reply_failed"])
def test_wake_settlement_survives_restart_without_accepting_a_late_result(tmp_path, monkeypatch, delivery):

    records = delivery_records.DeliveryRecords(tmp_path)
    token = "a" * 32
    ident = f"root-wake-1-{token}"
    assert records.reserve(_SESSION, ident, attempt=token) is None
    assert records.settle(_SESSION, ident, "reply_started", attempt="stale") is None
    assert records.known(_SESSION, ident) == "reserved"

    def unavailable(*_args):
        raise OSError("台帳を更新できない")

    if delivery != "reply_failed":
        monkeypatch.setattr(records, "_write", unavailable)
    records.settle(_SESSION, ident, delivery, attempt=token)
    restarted = delivery_records.DeliveryRecords(tmp_path)
    assert restarted.settle(_SESSION, ident, "not_delivered", attempt="stale") is None
    assert restarted.settle(_SESSION, ident, "not_delivered", attempt=token) is None
    receipt = restarted.receipt(_SESSION, ident)
    assert receipt and receipt["attempt"] == token
    assert receipt["mark"] == {"steered": "accepted", "not_delivered": "not_delivered", "reply_failed": "unconfirmed"}[delivery]
    assert restarted.receipt("other", ident) is None


@pytest.mark.asyncio
async def test_wake_stopped_before_admission_leaves_proof(tmp_path):

    manager = server_manager.AgentsServerManager()
    manager._delivery_store = delivery_records.DeliveryRecords(tmp_path)
    manager._force_stopping.add(_SESSION)
    ident = "root-wake-1-" + "b" * 32
    with pytest.raises(server_manager.ActionableError, match="未配送"):
        await manager.send_message(_SESSION, prompt="起こす", delivery_id=ident)
    receipt = delivery_records.DeliveryRecords(tmp_path).receipt(_SESSION, ident)
    assert receipt and receipt["mark"] == "not_delivered" and receipt["attempt"] == "b" * 32


@pytest.mark.asyncio
async def test_wake_rejected_during_preparation_recovers_without_starting_a_turn(tmp_path, monkeypatch):
    manager = server_manager.AgentsServerManager()
    manager._delivery_store = delivery_records.DeliveryRecords(tmp_path)
    ident = "root-wake-2-" + "c" * 32

    async def interrupted():
        raise asyncio.CancelledError

    monkeypatch.setattr(manager, "_drain_diagnostics", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await manager.send_message(_SESSION, prompt="起こす", delivery_id=ident)
    assert delivery_records.DeliveryRecords(tmp_path).known(_SESSION, ident) == "not_delivered"
