from __future__ import annotations

import asyncio
import json
import pathlib
import re
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    service_forward_delivery,
    service_forward_link,
    state,
)
from agent_toolkit._agents_server.session_errors import ActionableTimeoutError
from agent_toolkit._common import runtime_environment, send_delivery_ids, session_registry
from agent_toolkit._testing.agents_server_support import _manager_with_fake

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


_ENGINE_MODELS = {
    "claude": "claude:claude-sonnet-4-6/medium",
    "codex": "codex:gpt-6-sol/medium",
    "agy": "agy:gemini-3.1-pro/medium",
}


def _timeout_delivery_id(error: ActionableTimeoutError, session_id: str) -> str:
    match = re.search(r"delivery_id=([A-Za-z0-9_-]+)", str(error))
    assert match is not None
    delivery_id = match.group(1)
    assert f"atk agents show {session_id} --delivery-id {delivery_id}" in (error.next_action or "")
    return delivery_id


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
async def test_send_message_timeout_before_send_is_not_delivered_and_resend_delivers_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, engine: str
) -> None:
    """会話へ渡す前に待機期限を過ぎたsend_messageは照会でnot_deliveredと確定し、出し直しで1回だけ届く。

    pyfltr: allow-comment
    """
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", _ENGINE_MODELS[engine])
    async with _manager_with_fake(engine) as (manager, backend):
        started = await manager.start("execute", "初期タスク", str(tmp_path))
        sid = started["session_id"]
        manager.sessions[sid].status = "running"
        delivered: list[str] = []

        async def steer(target: state.SessionState, prompt: str, *, delivery_id: str | None = None) -> dict[str, Any]:
            delivered.append(prompt)
            return {"delivery": "steered", "label": target.label}

        monkeypatch.setattr(backend, "send_message", steer)
        lock = manager._resume_locks.setdefault(sid, asyncio.Lock())
        await lock.acquire()
        delivery_id = "fwd-" + "b" * 32
        with pytest.raises(ActionableTimeoutError) as exc_info:
            await manager.send_message(sid, "統合許可を送る", delivery_id=delivery_id, timeout=0.05)
        assert _timeout_delivery_id(exc_info.value, sid) == delivery_id
        lock.release()

        shown = await manager.show_session(sid, delivery_id=delivery_id)
        assert shown["delivery"]["mark"] == "not_delivered"
        assert shown["delivery"]["stage"] == "before_send"
        assert delivered == []

        resent = await manager.send_message(sid, "統合許可を送る", delivery_id=delivery_id, timeout=5.0)
        assert resent["delivery"] == "steered"
        assert sum("統合許可を送る" in body for body in delivered) == 1
        assert (await manager.show_session(sid, delivery_id=delivery_id))["delivery"]["mark"] == "accepted"

        unknown = await manager.show_session(sid, delivery_id="unknown-delivery-id")
        assert unknown["delivery"]["mark"] == "not_delivered"
        assert unknown["delivery"]["stage"] == "not_received"


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
async def test_send_message_settled_after_caller_gave_up_is_shown_and_not_delivered_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, engine: str
) -> None:
    """呼出元が未確定で去った後に受理された配送は照会でacceptedとなり、同じ配送IDの出し直しは二重に届かない。

    pyfltr: allow-comment
    """
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", _ENGINE_MODELS[engine])
    async with _manager_with_fake(engine) as (manager, backend):
        started = await manager.start("execute", "初期タスク", str(tmp_path))
        sid = started["session_id"]
        manager.sessions[sid].status = "running"
        entered = asyncio.Event()
        release = asyncio.Event()
        delivered: list[str] = []

        async def slow_steer(target: state.SessionState, prompt: str, *, delivery_id: str | None = None) -> dict[str, Any]:
            entered.set()
            await release.wait()
            delivered.append(prompt)
            return {"delivery": "steered", "label": target.label}

        monkeypatch.setattr(backend, "send_message", slow_steer)
        # 転送側の待機期限で呼出元へ未確定を返した後も、管理サービスでは配送が続く場面。  # pyfltr: allow-comment
        delivery_id = "fwd-" + "a" * 32
        first = asyncio.create_task(manager.send_message(sid, "統合許可を送る", delivery_id=delivery_id, timeout=5.0))
        await entered.wait()
        assert (await manager.show_session(sid, delivery_id=delivery_id))["delivery"]["mark"] == "reserved"
        release.set()
        assert (await first)["delivery"] == "steered"
        assert (await manager.show_session(sid, delivery_id=delivery_id))["delivery"]["mark"] == "accepted"

        resent = await manager.send_message(sid, "統合許可を送る", delivery_id=delivery_id, timeout=5.0)
        assert resent["delivery"] == "reply_duplicate"
        assert sum("統合許可を送る" in body for body in delivered) == 1


@pytest.mark.asyncio
async def test_send_message_timeout_during_send_is_settled_as_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """会話へ渡す途中で待機期限を過ぎた配送は予約のまま残らず、照会でunconfirmedと確定し、出し直しても重ねて配送しない。

    pyfltr: allow-comment
    """
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", _ENGINE_MODELS["claude"])
    async with _manager_with_fake("claude") as (manager, backend):
        started = await manager.start("execute", "初期タスク", str(tmp_path))
        sid = started["session_id"]
        manager.sessions[sid].status = "running"
        calls: list[str] = []
        send_timeout = 42.0
        timeout = asyncio.timeout
        deadline = timeout(None)

        async def stuck_steer(target: state.SessionState, prompt: str, *, delivery_id: str | None = None) -> dict[str, Any]:
            calls.append(prompt)
            deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        monkeypatch.setattr(backend, "send_message", stuck_steer)
        delivery_id = "fwd-" + "c" * 32
        with monkeypatch.context() as deadline_patch, pytest.raises(ActionableTimeoutError) as exc_info:
            deadline_patch.setattr(
                asyncio, "timeout", lambda seconds: deadline if seconds == send_timeout else timeout(seconds)
            )
            await manager.send_message(sid, "統合許可を送る", delivery_id=delivery_id, timeout=send_timeout)
        assert deadline.expired()
        assert _timeout_delivery_id(exc_info.value, sid) == delivery_id
        shown = await manager.show_session(sid, delivery_id=delivery_id)
        assert shown["delivery"]["mark"] == "unconfirmed"
        assert shown["delivery"]["stage"] == "after_send"

        resent = await manager.send_message(sid, "統合許可を送る", delivery_id=delivery_id, timeout=5.0)
        assert resent["delivery"] == "reply_ambiguous"
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_cli_show_with_delivery_id_returns_delivery_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`atk agents show <session_id> --delivery-id <id>`で配送結果を照会できる。

    pyfltr: allow-comment
    """
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-show-cli")
    async with _manager_with_fake("codex") as (manager, _backend):
        started = await manager.start("execute", "CLI照会", str(tmp_path))
        sid = started["session_id"]
        assert manager._status_writer is not None
        await manager._status_writer.flush_async()
        manager._deliveries().reserve(sid, "fwd-abc")
        manager._deliveries().settle(sid, "fwd-abc", "steered", stage="accepted", reason="応答で追送の受理を確認した")

        monkeypatch.setattr(
            "agent_toolkit._agents_server.commands._show_session", lambda _sid, _root: {"session_id": sid, "status": "running"}
        )
        with pytest.raises(SystemExit, match="0"):
            atk.main(["agents", "show", sid, "--delivery-id", "fwd-abc"])
        output = json.loads(capsys.readouterr().out)
        assert output["delivery"]["delivery_id"] == "fwd-abc"
        assert output["delivery"]["mark"] == "accepted"


def test_hook_send_message_delivery_id_reuses_until_success(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PreToolUse hookは未確定のsend_messageと同じ宛先・本文の再送へ同じdelivery_idを付け、成功後に解除する。

    pyfltr: allow-comment
    """
    monkeypatch.setenv("AGENT_TOOLKIT_STATE_DIR", str(tmp_path))
    session_id = "hook-parent-session"
    base_input = {"session_id": "child-1", "prompt": "テスト指示"}

    first = send_delivery_ids.reserve(session_id, base_input, "main")
    assert first is not None
    did = first["delivery_id"]
    assert isinstance(did, str) and did.startswith("hook-")

    retried = send_delivery_ids.reserve(session_id, base_input, "main")
    assert retried is not None and retried["delivery_id"] == did

    different = send_delivery_ids.reserve(session_id, {"session_id": "child-1", "prompt": "別の指示"}, "main")
    assert different is not None and different["delivery_id"] != did

    send_delivery_ids.release(session_id, "main", first)
    after_success = send_delivery_ids.reserve(session_id, base_input, "main")
    assert after_success is not None and after_success["delivery_id"] != did


def test_forwarder_reuses_delivery_id_after_uncertain_reply_and_clears_on_success(tmp_path: pathlib.Path) -> None:
    """Forwarderは未確定応答後の同一宛先・同一本文の再送へ同じdelivery_idを付け、正常応答後に解除する。

    pyfltr: allow-comment
    """
    caller = runtime_environment.CallerContext({}, tmp_path, connection_id="conn-test")
    forwarder = service_forward_link.Forwarder(caller)
    try:
        forwarder.peer = object()
        msg1: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "send_message", "arguments": {"session_id": "child-1", "prompt": "同じ指示"}},
        }
        with forwarder.condition:
            forwarder._prepare_send(msg1, False)
        did1 = msg1["params"]["arguments"]["delivery_id"]
        assert isinstance(did1, str) and did1.startswith("fwd-")

        msg2: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "send_message", "arguments": {"session_id": "child-1", "prompt": "同じ指示"}},
        }
        with forwarder.condition:
            forwarder._prepare_send(msg2, False)
        assert msg2["params"]["arguments"]["delivery_id"] == did1

        fp = service_forward_delivery.send_message_fingerprint({"session_id": "child-1", "prompt": "同じ指示"})
        assert fp is not None
        assert forwarder._pending_send_deliveries.get(fp) == did1
        forwarder._pending_send_deliveries.pop(fp, None)

        msg3: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "send_message", "arguments": {"session_id": "child-1", "prompt": "同じ指示"}},
        }
        with forwarder.condition:
            forwarder._prepare_send(msg3, False)
        assert msg3["params"]["arguments"]["delivery_id"] != did1
    finally:
        forwarder.peer = None
        forwarder.close()


def test_uncertain_start_created_session_appears_in_caller_agents_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """未確定で返ったstartが後で作った担当が、status未反映・alias未設定でも呼出元の`atk agents list`に出る。

    pyfltr: allow-comment
    """
    caller_session = "caller-uncertain-start"
    created_session = "d2239013-0000-4000-8000-000000000001"
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", caller_session)

    session_registry.publish(
        created_session,
        state=session_registry.PublicationState.PENDING_RUNNING,
        cwd=str(tmp_path),
        engine="claude",
        model="claude-sonnet-4-6",
        effort="medium",
        model_type="execute",
        launch_kind="delegate",
        launch_info=session_registry.LaunchInfo(label="delayed-worker", prompt="遅延起動された作業"),
        owner_root_session_id="mcp-process-root-1",
        launcher_session_id=caller_session,
        turn_seq=1,
    )

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])
    listing = json.loads(capsys.readouterr().out)
    ids = [item["session_id"] for item in listing["sessions"]]
    assert created_session in ids
