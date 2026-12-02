from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import launch_requests, mcp_tools, service_transport
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._atk import config
from agent_toolkit._common import runtime_environment
from agent_toolkit._testing.agents_server_support import _manager_with_fake


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_public_start_preserves_rejection_scope_and_ignores_unused_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = {
        "generation": "current",
        "server_instance": "isolated",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "sonnet", "high")])

    async with _manager_with_fake("claude") as (manager, backend), _manager_with_fake("claude") as (separate, _):
        for owner, selected in (("origin", manager), ("different", separate)):
            caller = runtime_environment.CallerContext(
                {"CODEX_THREAD_ID": owner, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, tmp_path
            )
            service.managers.conversations[owner] = Conversation(selected, caller)

        async def start(owner: str, **inputs: Any) -> CallToolResult:
            caller = service.managers.conversations[owner].caller
            with runtime_environment.bind(caller):
                result = await service.call_tool(
                    None, CallToolRequestParams(name="start", arguments={"cwd": str(tmp_path), "prompt": "調査", **inputs})
                )
            assert isinstance(result, CallToolResult)
            return result

        def rejection(result: CallToolResult) -> str:
            assert result.is_error and isinstance(result.content[0], TextContent)
            return result.content[0].text

        first = rejection(await start("origin", mode="delegate"))
        foreign = rejection(await start("different", mode="delegate"))
        second = rejection(await start("origin", mode="delegate"))
        assert "工程名:" in first and "実装・修正には`execute`" in first
        assert "同じ理由で続けて拒否された" not in first + foreign
        assert "同じ理由で続けて拒否された" in second and "別の委譲手段" in second
        assert not backend.start_calls
        accepted = await start("origin", mode="explore", whole_contract_path=str(tmp_path / "not-present.md"))
        assert not accepted.is_error and accepted.structured_content is not None
        assert "`whole_contract_path`は軽量起動" in accepted.structured_content["warnings"][0]["message"]
        assert len(backend.start_calls) == 1
        after_success = rejection(await start("origin", mode="delegate"))
        assert "同じ理由で続けて拒否された" not in after_success

        contract = tmp_path / "work-contract.md"
        contract.write_text("# 全体作業契約\n\n## 目的\n\n起動入力の検査。\n", encoding="utf-8")

        async def invalid_destination(owner: str, received: str, role: str = "add-wi") -> str:
            return rejection(
                await start(
                    owner,
                    mode="task",
                    prompt=None,
                    subagent_md_path=role,
                    whole_contract_path=str(contract),
                    extra_params={
                        "投入する要求": f"要求={received}=awi=登録する",
                        "引き継ぎ記録先": str(tmp_path / "handoff.md"),
                    },
                )
            )

        wrong_first = await invalid_destination("origin", "dotfiles")
        wrong_foreign = await invalid_destination("different", "../dotfiles")
        absolute_role = str(launch_requests.resolve_task_document_path("add-wi").resolve())
        wrong_second = await invalid_destination("origin", "../dotfiles", absolute_role)
        assert "受け取った不正な値: 'dotfiles'" in wrong_first
        assert "受け取った不正な値: '../dotfiles'" in wrong_second
        assert "同じ理由で続けて拒否された" not in wrong_first + wrong_foreign
        assert "同じ理由で続けて拒否された" in wrong_second
        another_reason = rejection(
            await start("origin", mode="task", prompt=None, subagent_md_path="add-wi", whole_contract_path=str(contract))
        )
        assert "同じ理由で続けて拒否された" not in another_reason
        assert "同じ理由で続けて拒否された" not in await invalid_destination("origin", "dotfiles")

        async def invalid_input_name(role: str) -> str:
            return rejection(
                await start(
                    "origin",
                    mode="task",
                    prompt=None,
                    subagent_md_path=role,
                    whole_contract_path=str(contract),
                    extra_params={"invalid name": "内容"},
                )
            )

        assert "invalid input name" in await invalid_input_name("add-wi")
        other_role = await invalid_input_name("exec")
        assert "invalid input name" in other_role and "同じ理由で続けて拒否された" not in other_role
        assert "同じ理由で続けて拒否された" in await invalid_input_name("exec")
