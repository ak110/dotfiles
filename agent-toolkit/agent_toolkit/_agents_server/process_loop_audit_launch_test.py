"""スーパーバイザーが監査役の起動に渡す引数が、agents_serverの`start`の検査を通ること。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server import launch_requests, mcp_tools
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_audit
from agent_toolkit._atk.loop.supervisor_test import FakeOps
from agent_toolkit._common import agents_server_tools
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.status_file_checkpoints import StartedBackend


def test_audit_arguments_pass_the_start_checks_of_the_audit_role(tmp_path: pathlib.Path) -> None:
    supervisor = sv.Supervisor(tmp_path / "supervisor", FakeOps(tmp_path))
    arguments = supervisor._audit_arguments()  # noqa: SLF001
    assert agents_server_tools.start_mode("start", arguments) == "task"
    launch_requests.validate_start_inputs(
        "task", subagent_md_path=arguments["role"], extra_params=arguments["params"], whole_contract_path="/contract.md"
    )
    launch_requests.validate_start_label(arguments["label"])
    model_type, prompt, _kind, _handoff = launch_requests.task_document_request(
        arguments["role"], arguments["params"], whole_contract_path=arguments["whole_contract_path"]
    )
    assert model_type == "review", "監査役は工程別設定のreviewの候補で起動する"
    assert model_type == supervisor_audit.AUDIT_MODEL_TYPE, "従量課金の可否も監査役の工程で判定する"
    assert "process-loop-audit.subagent.md" in prompt
    assert str(tmp_path / "supervisor") in prompt


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_audit_task_start_accepts_engine_restrictions(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """監査役（mode=task）の新規起動も、スーパーバイザーが外したengineを候補から除く。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:gpt-6-sol/medium,claude:test/medium")
    supervisor = sv.Supervisor(tmp_path / "supervisor", FakeOps(tmp_path))
    arguments = supervisor._audit_arguments()  # noqa: SLF001
    async with server_manager.AgentsServerManager() as manager:
        manager_conversation.activate(manager)
        for engine in ("claude", "codex"):
            install_backend(manager, engine, StartedBackend(manager.sessions, engine))
        manager_conversation.use(monkeypatch, manager)
        result = await mcp_tools.start(**arguments, excluded_engines=["codex"])
        assert manager.sessions[result["session_id"]].engine == "claude", "外したcodexを試さない"


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "launch",
    [
        {"role": "process-loop-audit", "handoff_from": "predecessor"},
        {"role": "explore", "prompt": "調べる"},
    ],
    ids=["task-handoff", "explore"],
)
async def test_engine_restrictions_are_refused_outside_new_delegate_and_task(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, launch: dict[str, str]
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        manager_conversation.use(monkeypatch, manager)
        with pytest.raises(ActionableError, match="軽い役割でない新規起動だけで指定できます"):
            await mcp_tools.start(str(tmp_path), payg_only_engines=["claude"], **launch)  # type: ignore[arg-type]
