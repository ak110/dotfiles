import asyncio
import contextlib
import json
from pathlib import Path

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import codex_replies, mcp_tools, service_io
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.codex_backend_support import _fake_app_server_manager, _wait_terminal

# pylint: disable=protected-access

pytestmark = [
    pytest.mark.usefixtures("agents_server_isolation", "codex_stable_plugin_roots", "own_process_tree"),
    pytest.mark.asyncio,
]


@pytest.mark.parametrize(
    ("scenario", "delivery", "mark"),
    [
        ("direct_unsent", "reply_failed", None),
        ("relay_loss", "reply_ambiguous", "unconfirmed"),
        ("matched", "reply_started", "accepted"),
        ("other_body", "reply_ambiguous", "unconfirmed"),
        ("other_body_before_read", "reply_ambiguous", "unconfirmed"),
        ("other_body_after_read", "reply_ambiguous", "unconfirmed"),
        ("lookup_failure", "reply_ambiguous", "unconfirmed"),
        ("other_id", "reply_ambiguous", "unconfirmed"),
        ("duplicate", "reply_ambiguous", "unconfirmed"),
        ("early_completed", "reply_started", "accepted"),
        ("silent", "reply_started", "accepted"),
    ],
)
async def test_codex_reply_delivery(
    scenario: str,
    delivery: str,
    mark: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if scenario == "silent":
        monkeypatch.setattr(codex_replies, "REPLY_START_RESPONSE_TIMEOUT", 0.2)
    runtime = service_io.Runtime("G1", {"generation": "G1", "process": "test"}, ResourceBroker("G1"))
    scope = service_io.bind(runtime) if scenario == "relay_loss" else contextlib.nullcontext()
    with scope:
        async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
            monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
            started = await manager.start("plan", "先の依頼", str(tmp_path))
            session_id = started["session_id"]
            session = await _wait_terminal(manager, session_id, fake)
            original_turn = session.turn_id
            client = backend._clients[session_id]
            original_count = len(fake.events("turn/start"))
            case = fake.log_path.with_suffix(".reply-scenario")
            if scenario == "direct_unsent":
                request = client.request

                async def close_before_request(method, params=None, **kwargs):
                    if method != "turn/start":
                        return await request(method, params, **kwargs)
                    monkeypatch.setattr(client, "request", request)
                    monkeypatch.setattr(client, "_closed", True)
                    try:
                        return await request(method, params, **kwargs)
                    finally:
                        monkeypatch.setattr(client, "_closed", False)

                monkeypatch.setattr(client, "request", close_before_request)
            elif scenario == "relay_loss":
                assert isinstance(client, service_io.CodexResource)
                case.write_text(scenario, encoding="utf-8")
                operation = client.resource.operation
                monkeypatch.setattr(client, "record_sent", lambda *_args: None)

                async def drop_relay_reply(name, **kwargs):
                    result = await operation(name, **kwargs)
                    arguments = kwargs.get("arguments", {})
                    if name == "call" and arguments.get("method") == "turn/start":
                        raise OSError("api_key=secret-value-not-for-diagnostics")
                    return result

                monkeypatch.setattr(client.resource, "operation", drop_relay_reply)
            else:
                case.write_text(scenario, encoding="utf-8")

            body = {"prompt": "同じ指示は2回送らない。", "delivery_id": "recovery-proof"}
            response = await mcp_tools.send_message(session_id, **body)
            assert response["delivery"] == delivery
            assert manager._deliveries().known(session_id, body["delivery_id"]) == mark
            turns = fake.events("turn/start")
            if scenario == "direct_unsent":
                assert len(turns) == original_count
                assert session.status == "completed" and session.turn_id == original_turn
                assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_started"
                assert len(fake.events("turn/start")) == original_count + 1
                assert manager._deliveries().known(session_id, body["delivery_id"]) == "accepted"
                assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_duplicate"
                await _wait_terminal(manager, session_id, fake)
            elif delivery == "reply_started":
                assert len(turns) == original_count + 1 and session.turn_id == turns[-1]["turn"]
                assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_duplicate"
                if scenario != "early_completed":
                    await _wait_terminal(manager, session_id, fake)
                assert session.status == "completed"
            else:
                assert len(turns) == original_count + 1
                shown = await mcp_tools.show_session(session_id)
                assert shown["status"] == "running"
                assert shown["turn_start"] == "ambiguous" and not shown["turn_id_known"]
                await manager.save_control_state()
                with pytest.raises(SystemExit, match="0"):
                    atk.main(["agents", "show", session_id])
                cli = json.loads(capsys.readouterr().out)
                assert cli["status"] == "running" and cli["turn_start"] == "ambiguous" and not cli["turn_id_known"]
                with pytest.raises(ActionableError, match="session is running"):
                    await mcp_tools.stop_session(session_id)
                assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_ambiguous"
                other = {**body, "delivery_id": "different-id"}
                assert (await mcp_tools.send_message(session_id, **other))["delivery"] == "reply_ambiguous"
                assert "書き込みの解放" in response["next_action"] and "本文が見つからないだけ" in response["next_action"]
                if scenario == "relay_loss":
                    assert "exception_type=OSError" in caplog.text
                    assert "transport=relay" in caplog.text and "sent_notice=False" in caplog.text
                    assert "secret-value-not-for-diagnostics" not in caplog.text
            assert len(fake.events("turn/start")) == original_count + 1


async def test_caller_cancelled_after_write_keeps_delivery_unconfirmed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, _backend, fake):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        session_id = (await manager.start("plan", "初回", str(tmp_path)))["session_id"]
        await _wait_terminal(manager, session_id, fake)
        fake.log_path.with_suffix(".reply-scenario").write_text("silent", encoding="utf-8")
        body = {"prompt": "完了前に応答を待つのをやめる指示", "delivery_id": "cancel-after-write"}
        request = asyncio.create_task(mcp_tools.send_message(session_id, **body))
        try:
            async with asyncio.timeout(5):
                while len(fake.events("turn/start")) != 2:
                    await asyncio.sleep(0.01)
            shown = await mcp_tools.show_session(session_id)
            assert shown["status"] == "starting"
            with pytest.raises(ActionableError, match="session is running"):
                await mcp_tools.stop_session(session_id)
        finally:
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        assert manager._deliveries().known(session_id, body["delivery_id"]) == "unconfirmed"
        assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_ambiguous"
        assert (await mcp_tools.send_message(session_id, **{**body, "delivery_id": "other"}))["delivery"] == "reply_ambiguous"
        assert len(fake.events("turn/start")) == 2
