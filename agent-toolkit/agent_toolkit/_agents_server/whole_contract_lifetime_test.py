"""全体作業契約が委譲元の会話の交代後も読めるか、読めなくなる場所なら起動時に委譲元へ警告が届くかを検証する。

managed-tempの日次掃引は、終了した会話の領域を委譲先が実行中でない間に回収する。
交代する委譲元（session登録簿にある担当）が一時領域の契約を渡すと、交代後に委譲先と孫が原本を読めなくなる。
明示指定・継承・既定の3つの経路について、一時領域の外の契約は交代後も同じパスで読め、一時領域の契約は起動時に警告する。
pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import launch_requests, mcp_tools
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import session_registry, task_documents
from agent_toolkit._testing import legacy_registry, manager_conversation
from agent_toolkit._testing.agents_server_support import _role_document_text

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_ORCHESTRATOR = "orchestrator-old"
_SUCCESSOR = "orchestrator-new"


def _manager(launcher: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        start=AsyncMock(return_value={"session_id": "child", "status": "running", "label": "担当"}),
        launcher_session_id=lambda: launcher,
        launcher_record_context=lambda: {"status": "unresolved"},
    )


def _inputs(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["task", "delegate"]) -> dict[str, Any]:
    monkeypatch.setattr(launch_requests, "_default_handoff_path", lambda _launcher=None: tmp_path / "child-handoff.md")
    if mode == "delegate":
        return {"prompt": "レーンの割当を実装する", "model_type": "chores"}
    document = task_documents.role_document_directory(tmp_path) / "task.subagent.md"
    document.parent.mkdir(parents=True)
    document.write_text(_role_document_text(("対象",)), encoding="utf-8")
    monkeypatch.setattr(launch_requests, "resolve_task_document_path", lambda *_args: document)
    monkeypatch.setattr(launch_requests, "_is_agent_toolkit_task_document", lambda *_args: True)
    return {"subagent_md_path": str(document), "extra_params": {"対象": "レーン"}}


def _register(session_id: str, prompt: str, cwd: pathlib.Path) -> None:
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine="claude",
        cwd=str(cwd),
        launch_info=session_registry.LaunchInfo(prompt=prompt),
    )


def _conversation_area(name: str) -> pathlib.Path:
    area = managed_temp.temp_root_path() / f"{managed_temp.SESSION_TEMP_PREFIX}-{name}"
    area.mkdir(parents=True, exist_ok=True)
    return area


def _durable_contract(tmp_path: pathlib.Path) -> pathlib.Path:
    contract = tmp_path / "state" / "process-loop" / "contract.md"
    contract.parent.mkdir(parents=True)
    contract.write_text("目的: 全レーンの成果を公開する\n", encoding="utf-8")
    assert not contract.resolve().is_relative_to(managed_temp.temp_root_path().resolve())
    return contract


def _warnings(response: dict[str, Any]) -> list[str]:
    return [item["message"] for item in response.get("warnings", []) if item.get("scope") == "work-contract"]


@pytest.mark.parametrize("mode", ["task", "delegate"])
@pytest.mark.asyncio
async def test_explicit_contract_in_temp_warns_rotating_launcher(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["task", "delegate"]
) -> None:
    contract = _conversation_area(_ORCHESTRATOR) / "work-contract.md"
    contract.write_text("目的: 全レーンの成果を公開する\n", encoding="utf-8")
    _register(_ORCHESTRATOR, "巡回を続ける", tmp_path)
    manager_conversation.use(monkeypatch, _manager(_ORCHESTRATOR))
    response = await mcp_tools.start(
        str(tmp_path), mode=mode, whole_contract_path=str(contract), **_inputs(tmp_path, monkeypatch, mode)
    )
    [warning] = _warnings(response)
    assert str(contract) in warning
    assert "whole_contract_path" in warning
    assert "交代" in warning


@pytest.mark.parametrize("mode", ["task", "delegate"])
@pytest.mark.asyncio
async def test_inherited_contract_in_temp_warns(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["task", "delegate"]
) -> None:
    contract = _conversation_area(_ORCHESTRATOR) / "work-contract.md"
    contract.write_text("目的: 全レーンの成果を公開する\n", encoding="utf-8")
    reference = launch_requests.whole_contract_reference(whole_contract_path=str(contract))
    assert reference is not None
    _register("lane-owner", "レーンを担当する\n\n" + reference, tmp_path)
    manager_conversation.use(monkeypatch, _manager("lane-owner"))
    response = await mcp_tools.start(str(tmp_path), mode=mode, **_inputs(tmp_path, monkeypatch, mode))
    [warning] = _warnings(response)
    assert str(contract) in warning


@pytest.mark.parametrize("mode", ["task", "delegate"])
@pytest.mark.asyncio
async def test_default_contract_of_rotating_launcher_warns(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["task", "delegate"]
) -> None:
    area = _conversation_area(_ORCHESTRATOR)
    contract = area / "work-contract.md"
    contract.write_text("目的: 全レーンの成果を公開する\n", encoding="utf-8")
    _register(_ORCHESTRATOR, "巡回を続ける", tmp_path)
    monkeypatch.setattr(launch_requests, "_HANDOFF_SESSION", (_ORCHESTRATOR,))
    monkeypatch.setattr(
        launch_requests._managed_temp,
        "find_session_temp",
        lambda session_id, **_kwargs: area if session_id == _ORCHESTRATOR else None,
    )
    manager = _manager(_ORCHESTRATOR)
    manager_conversation.use(monkeypatch, manager)
    response = await mcp_tools.start(str(tmp_path), mode=mode, **_inputs(tmp_path, monkeypatch, mode))
    assert f"全体作業契約: {contract}" in manager.start.await_args.args[1]
    [warning] = _warnings(response)
    assert str(contract) in warning


@pytest.mark.parametrize("mode", ["task", "delegate"])
@pytest.mark.asyncio
async def test_contract_in_temp_of_unregistered_conversation_does_not_warn(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["task", "delegate"]
) -> None:
    contract = _conversation_area("interactive") / "work-contract.md"
    contract.write_text("目的: 対話で頼まれた変更\n", encoding="utf-8")
    manager_conversation.use(monkeypatch, _manager("interactive"))
    response = await mcp_tools.start(
        str(tmp_path), mode=mode, whole_contract_path=str(contract), **_inputs(tmp_path, monkeypatch, mode)
    )
    assert _warnings(response) == []


@pytest.mark.parametrize("mode", ["task", "delegate"])
@pytest.mark.asyncio
async def test_durable_contract_is_read_after_rotation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["task", "delegate"]
) -> None:
    contract = _durable_contract(tmp_path)
    old_area = _conversation_area(_ORCHESTRATOR)
    _register(_ORCHESTRATOR, "巡回を続ける", tmp_path)
    inputs = _inputs(tmp_path, monkeypatch, mode)
    old = _manager(_ORCHESTRATOR)
    manager_conversation.use(monkeypatch, old)
    first = await mcp_tools.start(str(tmp_path), mode=mode, whole_contract_path=str(contract), **inputs)
    assert _warnings(first) == []
    _register("lane-owner", old.start.await_args.args[1], tmp_path)

    for child in old_area.iterdir():
        child.unlink()
    old_area.rmdir()
    _register(_SUCCESSOR, "巡回を続ける", tmp_path)
    lane = _manager("lane-owner")
    manager_conversation.use(monkeypatch, lane)
    second = await mcp_tools.start(str(tmp_path), mode=mode, **inputs)
    assert f"全体作業契約: {contract}" in lane.start.await_args.args[1]
    assert _warnings(second) == []
    assert contract.read_text(encoding="utf-8") == "目的: 全レーンの成果を公開する\n"


@pytest.mark.parametrize("mode", ["task", "delegate"])
@pytest.mark.asyncio
async def test_inherited_contract_lost_after_reclaim_is_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["task", "delegate"]
) -> None:
    area = _conversation_area(_ORCHESTRATOR)
    contract = area / "work-contract.md"
    contract.write_text("目的: 全レーンの成果を公開する\n", encoding="utf-8")
    reference = launch_requests.whole_contract_reference(whole_contract_path=str(contract))
    assert reference is not None
    _register("lane-owner", "レーンを担当する\n\n" + reference, tmp_path)
    contract.unlink()
    area.rmdir()
    manager = _manager("lane-owner")
    manager_conversation.use(monkeypatch, manager)
    response = await mcp_tools.start(str(tmp_path), mode=mode, **_inputs(tmp_path, monkeypatch, mode))
    assert "全体作業契約:" not in manager.start.await_args.args[1]
    [warning] = _warnings(response)
    assert str(contract) in warning
    assert "whole_contract_path" in warning
