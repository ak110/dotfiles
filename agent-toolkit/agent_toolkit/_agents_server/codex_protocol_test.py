"""Codexの拒否診断が公開結果とログへ資格情報を残さないことを検証する。"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from agent_toolkit._agents_server import codex, manager
from agent_toolkit._atk import usage_refresh
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.codex_provider_support import ProviderClient, backend_with_client, complete, set_connections

# 公開start/waitを実行するため、実backendをテスト用RPCへ接続する。

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.parametrize(
    "info",
    [{"apiKey": "short synthetic value"}, 'token="short synthetic value"', {"Authorization": "Bearer short-synthetic-value"}],
)
def test_jsonrpc_diagnostic_redacts_encoded_credentials(info):
    """構造化dataとその文字列内の認証値を、code・拒否理由を保持して伏せる。"""
    error = codex.JsonRpcResponseError("turn/start", -32600, "authentication denied\n401", {"codexErrorInfo": info})
    for diagnostic in error.diagnostic():
        assert "short synthetic value" not in diagnostic and "short-synthetic-value" not in diagnostic
        assert "code=-32600" in diagnostic and "authentication denied" in diagnostic and "401" in diagnostic
        assert "\n" not in diagnostic


@pytest.mark.parametrize(
    ("stage", "rpc"),
    [("thread/start", True), ("thread/resume", True), ("turn/start", True), ("turn/start", False)],
)
@pytest.mark.asyncio
async def test_rejection_diagnostics_redact_credentials(monkeypatch, tmp_path, provider_environment, caplog, stage, rpc):
    """合成した拒否のcode・原因を保ち、全記録経路から認証値を取り除く。"""
    del provider_environment
    monkeypatch.setattr(usage_refresh, "record_codex", lambda *_args, **_kwargs: None)
    reached = False
    if stage == "thread/resume":
        set_connections(monkeypatch, "subscription,payg")

    secrets = [
        "synthetic-bearer-value",
        "synthetic-basic-value",
        "synthetic-header-value",
        "synthetic api value",
        "synthetic-access-value",
        "synthetic-secret-value",
        "synthetic password value",
        "AbCd0123456789" * 4,
        "synthetic-nested-value",
    ]
    reason = (
        "authentication denied (401); "
        f"Authorization: Bearer {secrets[0]}; Proxy-Authorization: Basic {secrets[1]}; "
        f"X-API-Key={secrets[2]}; "
        f'{{"api_key": "{secrets[3]}", "access_token": "{secrets[4]}"}}; '
        f"client_secret={secrets[5]}; password='{secrets[6]}'; opaque={secrets[7]}"
    )
    caplog.set_level(logging.INFO, logger="agent-toolkit.agents-server.codex")
    async with manager.AgentsServerManager() as root:
        client = ProviderClient()
        client.allowed = stage == "thread/resume"
        # 起動の受付が返る前に再開の失敗が届くと、別の接続先で起動し直す。  pyfltr: allow-comment
        returned = asyncio.Event()
        async with backend_with_client(monkeypatch, client, root) as backend:
            install_backend(root, "codex", backend)
            original_request = client.request

            async def request(method, params=None, **kwargs):
                nonlocal reached
                if method == stage:
                    reached = True
                    if stage == "thread/resume":
                        await returned.wait()
                    if not rpc:
                        client.reader_failure = OSError("connection closed")
                        raise OSError(reason)
                    raise codex.JsonRpcResponseError(
                        method,
                        -32600,
                        reason,
                        {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401, "token": secrets[8]}}},
                    )
                return await original_request(method, params, **kwargs)

            monkeypatch.setattr(client, "request", request)
            monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.01)
            manager_conversation.activate(root)
            if stage == "thread/start":
                with pytest.raises(codex.AppServerError) as raised:
                    await root.start("codex:gpt-6-sol/high", "作業", str(tmp_path))
                public = str(raised.value)
            elif not rpc:
                started = await root.start("codex:gpt-6-sol/high", "作業", str(tmp_path))
                shown = await manager_conversation.show(root, "thread-codex")
                assert shown["status"] == "failed", "接続を失ったturnが終わらない"
                public = json.dumps([started, await manager_conversation.listed(root), shown])
                assert "authentication denied" not in public
            elif stage == "thread/resume":
                started = await root.start("codex:gpt-6-sol/high", "作業", str(tmp_path))
                await complete(backend, root.sessions["thread-codex"])
                response = await root.send_message("thread-codex", "続き")
                refusal = json.dumps(response["error"])
                assert response["delivery"] == "reply_failed" and "authentication denied" in refusal and "401" in refusal
                public = json.dumps([started, response, await manager_conversation.show(root, "thread-codex")])
            else:
                started = await root.start("codex:gpt-6-sol/high", "作業", str(tmp_path))
                returned.set()
                result = await manager_conversation.wait(root)
                assert result["status"] == "failed"
                public = json.dumps(
                    [
                        started,
                        result,
                        await manager_conversation.listed(root),
                        await manager_conversation.show(root, "thread-codex"),
                    ]
                )
                assert "authentication denied" not in public
                assert "paid-a" not in public and "paid-b" not in public
            assert reached, f"{stage}の拒否に到達しなかった"
            if rpc and stage != "thread/resume":
                logged = [record.getMessage() for record in caplog.records if "authentication denied" in record.getMessage()]
                assert logged
                assert all("401" in line for line in logged)
                assert all("code=-32600" in line for line in logged)
            elif not rpc:
                logged = [record.getMessage() for record in caplog.records if "開始不確定" in record.getMessage()]
                assert logged
                assert all("exception_type=OSError" in line for line in logged)
                assert "authentication denied" not in caplog.text
            for value in secrets:
                assert value not in public
                assert value not in caplog.text
                assert all(value not in str(record.args) for record in caplog.records)
