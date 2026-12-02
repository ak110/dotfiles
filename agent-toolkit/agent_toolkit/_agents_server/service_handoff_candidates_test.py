from __future__ import annotations

import os
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import mcp_tools, service_transport
from agent_toolkit._agents_server.codex_start import CodexQuotaUnavailable
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._atk import config
from agent_toolkit._common import runtime_environment
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, _manager_with_fake, install_backend


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["alternate", "fallback", "removed", "real-limit", "not-resolved", "unconfirmed"])
async def test_handoff_defers_synthetic_unavailable_predecessor(tmp_path, monkeypatch, case):
    predecessor_candidate = ("claude", "previous", "medium")
    alternative = ("codex", "other", "high")
    candidates = [predecessor_candidate]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: candidates)
    target = {
        "generation": "current",
        "server_instance": "isolated",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
    async with _manager_with_fake("claude") as (manager, claude):
        caller = runtime_environment.CallerContext(
            {"CODEX_THREAD_ID": "parent", "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, tmp_path
        )
        service.managers.conversations["parent"] = Conversation(manager, caller)
        codex = FakeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", codex)

        async def call(name, **arguments):
            with runtime_environment.bind(caller):
                return await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))

        handoff = tmp_path / "handoff.md"
        handoff.write_text("成果と未完の条件", encoding="utf-8")
        initial = await call("start", mode="explore", prompt=f"元の作業\n引き継ぎ記録先: {handoff}", cwd=str(tmp_path))
        assert not initial.is_error
        predecessor = initial.structured_content["session_id"]
        failure = {"apiErrorStatus": 429, "message": "利用上限で拒否"}
        if case not in {"real-limit", "not-resolved"}:
            failure["configuredModelChanged"] = True
        _complete(manager.sessions[predecessor], error=failure)
        if case == "removed":
            candidates[:] = [alternative]
        elif case != "not-resolved":
            candidates[:] = [predecessor_candidate, alternative]
        denied = AsyncMock(
            side_effect=OSError("送信後の応答が不明")
            if case == "unconfirmed"
            else CodexQuotaUnavailable("usageLimitExceeded api_key=test-only-value", "解除を待つ", None)
        )
        if case != "alternate":
            monkeypatch.setattr(codex, "start", denied)

        started = await call("start", handoff_from=predecessor, handoff_record_only=True)
        if case == "alternate":
            assert not started.is_error and started.structured_content["launch_identity"]["engine"] == "codex"
            assert len(claude.start_calls) == 1
        elif case == "fallback":
            assert not started.is_error and started.structured_content["launch_identity"]["model"] == "previous"
            assert denied.await_count >= 1 and len(claude.start_calls) == 2
        else:
            assert started.is_error and len(claude.start_calls) == 1
            assert (denied.await_count == 0) is (case == "not-resolved")
            shown = await call("show", session_id=predecessor)
            observed = await call("start_status", request_id=shown.structured_content["handoff_request_id"])
            if case == "unconfirmed":
                assert observed.structured_content["request_status"] == "unknown"
                assert "diagnostics" not in observed.structured_content
                return
            assert observed.structured_content["request_status"] == "failed"
            diagnostic = "\n".join(observed.structured_content["diagnostics"])
            if case != "not-resolved":
                assert "codex:other/high: usageLimitExceeded" in diagnostic
                assert "[REDACTED]" in diagnostic and "test-only-value" not in diagnostic
            if case in {"real-limit", "not-resolved"}:
                assert "claude:previous/medium: 429:rate_limit" in diagnostic
