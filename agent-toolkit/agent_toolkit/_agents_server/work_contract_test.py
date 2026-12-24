from __future__ import annotations

import pathlib
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import launch_requests, mcp_tools, session_handoff
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk.loop import judgment, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._common import delegated_session, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import _role_document_text

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_WORK_CONTRACT_PROCEDURE = "skills/work-contract/SKILL.md"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.asyncio
async def test_delegate_with_explicit_record_uses_single_path(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, newline: str
) -> None:
    path = tmp_path / "explicit.md"
    monkeypatch.setattr(launch_requests, "_default_handoff_path", lambda *_: pytest.fail("生成不要"))
    manager = SimpleNamespace(
        start=AsyncMock(return_value={"session_id": "child", "status": "running", "label": "担当"}),
        launcher_session_id=lambda: None,
    )
    manager_conversation.use(monkeypatch, manager)
    response = await mcp_tools.start(
        str(tmp_path), mode="delegate", prompt=f"引き継ぎ記録先: {path}（新規）{newline}作業", model_type="chores"
    )
    prompt = manager.start.await_args.args[1]
    assert sum(line.startswith("引き継ぎ記録先:") for line in prompt.splitlines()) == 1
    assert response["handoff_record_path"] == str(path)
    assert delegated_session.handoff_environment(prompt) == {delegated_session.HANDOFF_PATH_ENV: str(path)}


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("value", ["relative.md", "", "（新規）"])
@pytest.mark.asyncio
async def test_delegate_rejects_unreadable_record_line(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, value: str, newline: str
) -> None:
    manager = SimpleNamespace(start=AsyncMock(), launcher_session_id=lambda: None)
    manager_conversation.use(monkeypatch, manager)
    with pytest.raises(ActionableError, match="絶対パス"):
        await mcp_tools.start(
            str(tmp_path), mode="delegate", prompt=f"引き継ぎ記録先: {value}{newline}作業", model_type="chores"
        )
    manager.start.assert_not_awaited()


@pytest.mark.parametrize("handoff_input", [None, "auto", "新規", "継続"])
def test_normal_task_gets_one_record_path(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    handoff_input: str | None,
) -> None:
    root = tmp_path / "retained-plugin"
    document = task_documents.role_document_directory(root) / "task.subagent.md"
    document.parent.mkdir(parents=True)
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    names = ("対象", "引き継ぎ記録先") if handoff_input is not None else ("対象",)
    document.write_text(_role_document_text(names), encoding="utf-8")
    monkeypatch.setattr(launch_requests, "resolve_task_document_path", lambda *_args: document)
    monkeypatch.setattr(launch_requests, "_is_agent_toolkit_task_document", lambda *_args: True)
    handoff = tmp_path / "handoff.md"
    monkeypatch.setattr(launch_requests, "_default_handoff_path", lambda _launcher=None: handoff)
    params = {"対象": "A全体"}
    explicit = handoff_input in {"新規", "継続"}
    if explicit:
        params["引き継ぎ記録先"] = f"{handoff}（{handoff_input}）"
    _model, prompt, kind, path = launch_requests.task_document_request(str(document), params)
    assert kind == "delegate"
    assert path == (None if explicit else handoff)
    designation = handoff_input if explicit else "新規"
    assert prompt.count(f"引き継ぎ記録先: {handoff}（{designation}）") == (2 if handoff_input is None else 1)
    if explicit:
        assert sum(line.startswith("引き継ぎ記録先:") for line in prompt.splitlines()) == 1
        assert delegated_session.handoff_environment(prompt) == {delegated_session.HANDOFF_PATH_ENV: str(handoff)}
    assert "そこから戻せない値" in prompt and _WORK_CONTRACT_PROCEDURE not in prompt
    assert not handoff.exists()


@pytest.mark.asyncio
async def test_delegate_preserves_original_and_returns_same_record(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "handoff.md"
    monkeypatch.setattr(launch_requests, "_default_handoff_path", lambda _launcher=None: path)
    manager = SimpleNamespace(
        start=AsyncMock(return_value={"session_id": "child", "status": "running", "label": "担当"}),
        launcher_session_id=lambda: None,
    )
    manager_conversation.use(monkeypatch, manager)
    original = "Aを変更する。\n追加指示の後もA全体を検収する。"
    response = await mcp_tools.start(str(tmp_path), mode="delegate", prompt=original, model_type="chores")
    delivered = manager.start.await_args.args[1]
    assert delivered.startswith(original + "\n\n")
    assert f"引き継ぎ記録先: {path}（新規）" in delivered
    assert response["handoff_record_path"] == str(path)
    assert "そこから戻せない値" in delivered and _WORK_CONTRACT_PROCEDURE not in delivered
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["explore", "shell", "write"])
@pytest.mark.parametrize("explicit_contract", [False, True])
async def test_lightweight_start_does_not_allocate_record(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal["explore", "shell", "write"],
    explicit_contract: bool,
) -> None:
    result = {"session_id": "child", "status": "running", "label": "軽量"}
    manager = SimpleNamespace(start=AsyncMock(return_value=result))
    manager_conversation.use(monkeypatch, manager)
    inputs: dict[str, Any] = (
        {"command": "pwd", "summary_policy": "終了状態"} if mode == "shell" else {"prompt": "自己完結した作業"}
    )
    if explicit_contract:
        inputs["whole_contract_path"] = str(tmp_path / "absent-contract.md")
    if mode == "write":
        inputs.update(model_override="user_instruction")
    response = await mcp_tools.start(str(tmp_path), mode=mode, **inputs)
    assert "handoff_record_path" not in response
    manager.start.assert_awaited_once()
    warnings = response.get("warnings", [])
    if explicit_contract:
        assert any(w["scope"] == "startup-input" and "無視しました" in w["message"] for w in warnings)
    else:
        assert not any(w["scope"] == "startup-input" for w in warnings)


@pytest.mark.parametrize("kind", ["explore", "shell", "write"])
@pytest.mark.parametrize("explicit_contract", [False, True])
@pytest.mark.asyncio
async def test_lightweight_task_does_not_deliver_contract_materials(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    explicit_contract: bool,
) -> None:
    """軽量な役割指定taskは全体契約の確認と専用記録・資料の配送を経由しない。"""
    document = task_documents.role_document_directory(tmp_path) / "task.subagent.md"
    document.parent.mkdir(parents=True)
    document.write_text(_role_document_text(("対象",), mode=kind), encoding="utf-8")
    monkeypatch.setattr(launch_requests, "resolve_task_document_path", lambda *_args: document)
    monkeypatch.setattr(launch_requests, "_is_agent_toolkit_task_document", lambda *_args: True)
    monkeypatch.setattr(launch_requests, "_HANDOFF_SESSION", ("whole-session",))
    monkeypatch.setattr(launch_requests._managed_temp, "find_session_temp", lambda *_args, **_kwargs: tmp_path)
    result = {"session_id": "child", "status": "running", "label": "軽量"}
    operation = AsyncMock(return_value=result)
    manager = SimpleNamespace(
        launcher_session_id=lambda: None,
        launcher_record_context=lambda: {},
        start=operation,
    )
    manager_conversation.use(monkeypatch, manager)
    inputs: dict[str, Any] = {"whole_contract_path": str(tmp_path / "absent-contract.md")} if explicit_contract else {}
    response = await mcp_tools.start(str(tmp_path), subagent_md_path=str(document), extra_params={"対象": "調査"}, **inputs)
    operation.assert_awaited_once()
    call = operation.await_args
    assert call is not None
    assert call.kwargs["launch_kind"] == kind
    assert "handoff_record_path" not in response
    prompt = call.args[1]
    assert "引き継ぎ記録先:" not in prompt
    assert "全体作業契約:" not in prompt
    assert _WORK_CONTRACT_PROCEDURE not in prompt


@pytest.mark.asyncio
async def test_whole_contract_path_rejected_for_handoff(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    whole = tmp_path / "work-contract.md"
    whole.write_text("目的: A全体\n", encoding="utf-8")
    manager = SimpleNamespace(
        launcher_session_id=lambda: None,
        start=AsyncMock(),
        start_handoff=AsyncMock(),
    )
    manager_conversation.use(monkeypatch, manager)
    with pytest.raises(ActionableError) as caught:
        await mcp_tools.start(handoff_from="prior", whole_contract_path=str(whole))
    assert "whole_contract_path" in caught.value.reason
    assert "委譲先は起動していない" in caught.value.message or "handoff_from" in caught.value.reason
    for operation in (manager.start, manager.start_handoff):
        operation.assert_not_awaited()


def test_successor_reads_same_record_after_followup(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "handoff.md"
    session = SessionState(
        session_id="prior",
        cwd=str(tmp_path),
        engine="codex",
        prompt=f"引き継ぎ記録先: {path}（新規）",
        followup_prompts=("A-bをc'へ",),
    )
    prompt = session_handoff.compose_prompt(session, tmp_path / "conversation.md", ())
    assert sum(line.startswith("引き継ぎ記録先:") for line in prompt.splitlines()) == 1
    assert f"引き継ぎ記録先: {path}（継続）" in prompt
    assert delegated_session.handoff_environment(prompt) == {delegated_session.HANDOFF_PATH_ENV: str(path)}
    assert "A-bをc'へ" in prompt


def test_process_loop_contract_delivers_only_the_kept_user_instructions(tmp_path: pathlib.Path) -> None:
    contract = tmp_path / "contract.md"
    contract.write_text(
        "# 契約\n\n目的: 進める。\n\n## 有効なユーザーの指示\n\n- 先にClaudeで始める。\n\n## この場所の段取り\n\n- 上限3\n",
        encoding="utf-8",
    )
    reference = launch_requests.whole_contract_reference(whole_contract_path=str(contract))
    assert reference is not None
    assert "- 先にClaudeで始める。" in reference
    assert "上限3" not in reference and "全文読み" not in reference
    assert delegated_session.prompt_whole_contract_path(f"依頼\n\n{reference}") == contract


def test_lane_reason_and_drain_are_in_what_the_successor_receives(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """有効な指示があっても、段取りと終了待ちは後任の受け取る本文にあり、担当への契約の案内にはない。  pyfltr: allow-comment"""
    monkeypatch.setattr(judgment, "lanes", lambda: frozenset())
    directory = tmp_path / "supervisor"
    ops = FakeOps(tmp_path)
    ops.remains = supervisor_records.Remains(1, ("動いている担当: レーン",), ("処理中のWI: a.md",))
    supervisor = sv.Supervisor(directory, ops)
    supervisor.step(NOW, "gen-1")
    first = supervisor.state.orchestrator
    assert first is not None
    supervisor.state.kept.append({"id": "msg-1", "text": "先にClaudeで始める", "at": NOW})
    judgment.update_lane_reason(directory, first, "lane-01の統合後にレーンを足す")

    def rotate(at: float) -> tuple[str, str]:
        previous = supervisor.state.orchestrator
        assert previous is not None
        ops.status[previous] = "failed"
        supervisor.step(at, "gen-1")
        assert supervisor.state.orchestrator not in (None, previous)
        arguments = ops.arguments[-1]
        contract = arguments["whole_contract_path"]
        body, _ = launch_requests.delegate_request(arguments["prompt"], whole_contract_path=contract)
        reference = launch_requests.whole_contract_reference(whole_contract_path=contract)
        assert reference is not None and "先にClaudeで始める" in reference and reference in body
        return body, reference

    body, reference = rotate(NOW + 700)
    assert body.count(sv.LANE_REASON_HEADING) == 1 and "lane-01の統合後にレーンを足す" in body
    assert "## 終了待ち" not in body
    assert sv.LANE_REASON_HEADING not in reference and "lane-01の統合後" not in reference

    assert drain.request(directory, NOW + 705, {"a.md"})
    supervisor.step(NOW + 710, "gen-1")
    body, reference = rotate(NOW + 1400)
    assert "## 終了待ち" in body and "lane-01の統合後にレーンを足す" in body
    assert "## 終了待ち" not in reference
