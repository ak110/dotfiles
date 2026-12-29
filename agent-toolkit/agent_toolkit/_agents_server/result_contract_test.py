from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    claude,
    cli_turn,
    codex,
    launch_prompts,
    launch_requests,
    manager,
    manager_types,
    opencode,
    result_contract,
    resume_waits,
    state,
)
from agent_toolkit._common import session_registry, task_documents
from agent_toolkit._testing import agent_calls, legacy_registry, manager_conversation
from agent_toolkit._testing.agents_server_support import ResultMessage


def _task_session(tmp_path: pathlib.Path) -> state.SessionState:
    plugin = tmp_path / "agent-toolkit"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "agent-toolkit"}', encoding="utf-8")
    roles = task_documents.role_document_directory(plugin)
    roles.mkdir(parents=True)
    document = roles / "exec.subagent.md"
    document.write_text("# 担当\n", encoding="utf-8")
    return state.SessionState("task", str(tmp_path), prompt=task_documents.task_prompt_header(document))


@pytest.mark.parametrize("legacy", [False, True])
def test_reader_fit_result_reads_front_loaded_and_legacy_targets(tmp_path: pathlib.Path, legacy: bool) -> None:
    session = _task_session(tmp_path)
    document = task_documents.launched_task_document(session.prompt)
    assert document is not None
    role = document.with_name("reader-fit-review.subagent.md")
    role.write_text(
        "---\nmode: explore\nmodel_type: review\nwrites_worktree: false\nrequired_inputs: [成果物]\n---\n",
        encoding="utf-8",
    )
    target = str(tmp_path / "actual.md")
    inputs = f"\n入力:\n成果物: {target}"
    references = "# 手順\n入力:\n成果物: /example.md\n"
    session.prompt = task_documents.task_prompt_header(role) + (
        "\n" + references + inputs
        if legacy
        else "\n役割: reader-fit-review" + inputs + task_documents.TASK_PROMPT_REFERENCES + references
    )
    message = (
        f"状態: completed\n- 成果物: {target}\n  完了状態: completed\n  比較資料: 全文\n"
        "  判定: 指摘なし\n  根拠: 本文を照合済み"
    )
    assert result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message}) is None
    reason = result_contract.invalid_result_reason(
        session, {"status": "completed", "agent_message": message.replace(target, "/example.md")}
    )
    assert reason is not None and target in reason


def _reader_fit_session(tmp_path: pathlib.Path) -> tuple[state.SessionState, str]:
    target = tmp_path / "対象.md"
    target.write_text("# 対象\n本文\n", encoding="utf-8")
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "reader-fit-review")
    _, prompt, kind, _ = launch_requests.task_document_request(
        str(role),
        {
            "成果物": str(target),
            "種別": "エンドユーザー向け文書",
            "読者像": "画面設計を読む開発者",
            "修正範囲": "新規の全文",
            "比較資料": json.dumps([{"比較元本文": "新規", "今回差分": "全文", "現行本文": str(target)}], ensure_ascii=False),
        },
    )
    return state.SessionState("reader-fit", str(tmp_path), prompt=prompt, launch_kind=kind), str(target)


def _reader_fit_reason(session: state.SessionState, message: str) -> str | None:
    return result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message})


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_explore_common_result_contract_is_published_without_recovery(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("explore", str(tmp_path), launch_kind="explore")
    message = "状態: completed\n結果: 割当範囲の調査を完了\n根拠: 確認した本文と観測結果"

    cli_turn.finalize_turn(session, {"status": "completed", "agent_message": message, "error": None})

    assert session.result_available
    assert session.status == "completed" and session.agent_message == message
    assert not session.result_contract_recovery_pending and not session.awaiting_auto_resume


@pytest.mark.parametrize(
    ("message", "valid"),
    [
        ("状態: completed\n結果: 調査済み\n気付いた改善点: 対象の改善案", True),
        ("結果: 調査済み\n状態: completed", True),
        ("状態: completed  \n結果: 調査済み", True),
        ("状態: complete  \n結果: 調査済み", False),
        (" 状態: completed  \n結果: 調査済み", True),
        ("このターンの結果をまとめます。\n\n状態: completed\n\n結果:\n- 処置済み", True),
        ("結果: 調査済み\n状態: completed  \n根拠: 観測済み", True),
        ("調査は終わった。状態: completed\n結果: 調査済み", True),
        ("- **状態: completed**\n- 結果: 調査済み", True),
        ("完了: 調査済み", True),
        ("結果: 読了部分\n続行できない区分: owner_input\n続行できない理由: 入力が必要\n気付いた改善点: 改善案", True),
        ("結果: 読了部分\n  続行できない区分: external_wait\n  続行できない理由: 外部完了待ち\n根拠: 観測済み", True),
        ("続行できない理由: 入力が必要", True),
        ("続行できない区分: unknown\n続行できない理由: 入力が必要\n気付いた改善点: 改善案", True),
        ("続行できない区分: owner_input\n 続行できない理由: 入力が必要", True),
        ("待機中: session-1", True),
        ("結果: 調査済み", False),
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_freeform_explore_publishes_common_contract(tmp_path: pathlib.Path, message: str, valid: bool) -> None:
    session = state.SessionState("explore", str(tmp_path), launch_kind="explore")

    if valid and "続行できない理由:" in message:
        session.result_contract_recovery_consumed = True
    cli_turn.finalize_turn(session, {"status": "completed", "agent_message": message, "error": None})
    assert session.result_available is valid
    assert session.result_contract_recovery_pending is not valid
    if valid:
        assert session.agent_message == message and session.status == "completed"
    else:
        assert session.pending_result is not None and session.pending_result["agent_message"] == message
        session.result_contract_recovery_consumed = True
        state.begin_reply(session)
        cli_turn.finalize_turn(session, {"status": "completed", "agent_message": message, "error": None})
        assert session.result_available and session.status == "completed"
        assert session.agent_message == message
        assert session.error is not None and "resultContract" in session.error


@pytest.mark.parametrize(
    ("message", "rechecked"),
    [
        ("状態: completed  \n結果: 完了\n根拠: 観測済み", False),
        ("続行できない区分: owner_input\n続行できない理由: 委譲元の入力が必要", True),
        ("  続行できない区分: permission_denied\n  続行できない理由: 権限が必要", True),
        ("続行できない区分: context_handoff\n続行できない理由: 再開情報は/tmp/handoff.md。残りは検証", False),
        (
            "続行できない区分: context_handoff\n続行できない理由: 残りは検証\n"
            "続行できない区分: owner_input\n続行できない理由: 委譲元の入力が必要",
            True,
        ),
        ("続行できない区分: external_wait\n続行できない理由: 回答待ち", False),
        (
            "続行できない区分: external_wait\n続行できない理由: 回答待ち\n"
            "続行できない区分: context_handoff\n続行できない理由: 残りは検証",
            False,
        ),
        (
            "続行できない区分: external_wait\n続行できない理由: 回答待ち\n"
            "続行できない区分: owner_input\n続行できない理由: 委譲元の入力が必要",
            True,
        ),
        ("待機中: session-1", False),
    ],
)
def test_valid_result_is_not_held(tmp_path: pathlib.Path, message: str, rechecked: bool) -> None:
    session = _task_session(tmp_path)
    result = {"status": "completed", "agent_message": message, "error": None}

    if rechecked:
        assert result_contract.hold_invalid_result(session, result)
        session.result_contract_recovery_consumed = True
    assert not result_contract.hold_invalid_result(session, result)
    assert result["error"] is None


@pytest.mark.parametrize(
    "message",
    [
        "続行できない理由: 入力が必要",
        "続行できない区分: unknown\n続行できない理由: 入力が必要",
        "```text\n続行できない区分: owner_input\n続行できない理由: 入力が必要\n```",
        "- 続行できない区分: `owner_input`\n  - 続行できない理由: 入力が必要",
    ],
)
def test_reported_shortage_is_rechecked_once_in_any_layout(tmp_path: pathlib.Path, message: str) -> None:
    session = _task_session(tmp_path)
    result: dict[str, Any] = {"status": "completed", "agent_message": message, "error": None}

    assert result_contract.hold_invalid_result(session, result)
    assert session.awaiting_auto_resume and session.pending_result == result
    assert session.result_contract_recovery_reason == "不足の前提を再確認し、担当内で補える残工程を完遂してください"
    session.result_contract_recovery_consumed = True
    assert not result_contract.hold_invalid_result(session, result)
    assert result["error"] is None


@pytest.mark.parametrize("launch_kind", ["delegate", "shell", "write"])
@pytest.mark.parametrize(
    ("message", "valid"),
    [
        ("正常な自由本文", False),
        ("続行できない理由: 入力が必要", True),
        ("状態: completed", True),
        ("続行できない区分: owner_input\n続行できない理由: 入力が必要", True),
        ("待機中: child", True),
        ("残りは子の完了で再開する。\n\n待機中: child\n", True),
        ("残りは子の完了で再開する。\n待機中: child\nほかの結果もある。", True),
        ("このターンは待つ。\n```text\n待機中: child\n```", True),
        ("```\n状態: completed\n```", True),
        ("いまは待機に入る。\n\n状態: completed\n\n結果: 処置済み", True),
        ("返す形の例: 続行できない区分: <区分>", False),
        ("担当の返却を待ってから、残りの2件に進みます。", False),
    ],
)
def test_freeform_result_contract(tmp_path: pathlib.Path, launch_kind: state.LaunchKind, message: str, valid: bool) -> None:
    session = state.SessionState("delegate", str(tmp_path), prompt="自由本文", launch_kind=launch_kind)
    held = result_contract.hold_invalid_result(session, {"status": "completed", "agent_message": message, "error": None})
    assert held is (not valid and launch_kind != "shell")


@pytest.mark.parametrize("message", [None, "", "次に試験を実行します。"])
def test_task_result_without_any_result_line_is_asked_to_continue_once(tmp_path: pathlib.Path, message: str | None) -> None:
    session = _task_session(tmp_path)
    result: dict[str, Any] = {"status": "completed", "agent_message": message, "error": None}
    assert result_contract.hold_invalid_result(session, result)
    session.result_contract_recovery_consumed = True
    assert not result_contract.hold_invalid_result(session, result)
    assert result["status"] == "completed" and result["agent_message"] == message
    error = result["error"]
    assert isinstance(error, dict)
    assert error["resultContract"] and error["nextAction"] == result_contract.RECOVERY_NEXT_ACTION


def test_resident_orchestrator_turn_is_not_a_completion_report(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("resident", str(tmp_path), prompt="巡回せよ", launch_kind="delegate", model_type="orchestrate")
    result = {"status": "completed", "agent_message": "2レーンとも作業中なので、このターンを終えます。", "error": None}
    assert not result_contract.hold_invalid_result(session, result)
    assert result["error"] is None


@pytest.mark.parametrize("status", ["failed", "interrupted"])
def test_non_completed_result_preserves_existing_recovery(tmp_path: pathlib.Path, status: str) -> None:
    session = _task_session(tmp_path)

    assert not result_contract.hold_invalid_result(
        session, {"status": status, "agent_message": "続行できない理由: 入力が必要", "error": {"type": "usage_limit"}}
    )
    assert session.pending_result is None and not session.awaiting_auto_resume


@pytest.mark.parametrize("engine", ["codex", "claude", "agy", "opencode"])
@pytest.mark.parametrize("launch_kind", ["delegate", "shell"])
@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize(
    ("message", "held"),
    [
        ("状態: completed\n結果: 完了\n根拠: 検証済み", False),
        ("結果: 完了\n状態: completed", False),
        ("続行できない区分: owner_input\n続行できない理由: 入力が必要", False),
        ("続行できない理由: 入力が必要", False),
        ("次に試験を実行します。", True),
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_backend_terminal_boundary_checks_task_result(
    tmp_path: pathlib.Path, engine: str, launch_kind: state.LaunchKind, message: str, held: bool, recovered: bool
) -> None:
    session = _task_session(tmp_path)
    session.launch_kind = launch_kind
    session.result_contract_recovery_consumed = recovered
    session.agent_message = message
    noted = recovered and held
    recheck = not held and "続行できない理由:" in message
    held = (held or recheck) and not recovered
    if engine == "codex":
        async with codex.AppServerManager() as backend:
            backend.sessions[session.session_id] = session
            await backend._handle_notification(  # noqa: SLF001
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": session.session_id,
                        "turn": {"id": "turn", "status": "completed", "error": None},
                    },
                }
            )
    elif engine == "claude":
        async with claude.ClaudeServerManager() as backend:
            await backend._consume_result_message(session, ResultMessage(message))  # noqa: SLF001
    elif engine == "agy":
        async with antigravity.AntigravityManager() as backend:
            session.agent_message = message
            await backend.process_event(session, {"result": {"stopReason": "end_turn"}})
    else:
        async with opencode.OpenCodeManager() as backend:
            await backend.process_event(session, {"type": "text", "part": {"text": message}})
            backend.finish_process(session, 0, "", False)
    assert session.result_contract_recovery_pending is held
    assert session.result_available is not held
    if held:
        assert session.pending_result is not None
        assert session.pending_result["agent_message"] == message
    else:
        assert session.agent_message == message
        assert session.status == "completed"
        if noted:
            assert session.error is not None and "resultContract" in session.error


@pytest.mark.parametrize("delivery_failure", [False, True])
@pytest.mark.parametrize("explore", [False, True])
@pytest.mark.parametrize("role", [False, True])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_manager_recovers_once_and_preserves_delivery_failure(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    delivery_failure: bool,
    explore: bool,
    role: bool,
) -> None:
    session = _task_session(tmp_path)
    children = {
        "live_child_session_ids": {"child-running"},
        "terminal_child_session_ids": {"child-completed"},
        "codex_live_subagent_thread_ids": {"thread-running"},
        "codex_terminal_subagent_thread_ids": {"thread-completed"},
    }
    for name, identifiers in children.items():
        getattr(session, name).update(identifiers)
    if explore:
        session.launch_kind = "explore"
        if not role:
            session.prompt = "調査せよ"
    message = "未読が残る" if explore and not role else "続行できない理由: 分割読取が残る"
    assert result_contract.hold_invalid_result(session, {"status": "completed", "agent_message": message, "error": None})

    async def reply(current: state.SessionState, prompt: str) -> dict[str, str]:
        assert current is session and "診断:" in prompt
        assert "状態: completed" in prompt and "続行できない区分:" in prompt
        resume_waits.claim_hold(current)
        state.begin_reply(current, preserve_waits=True)
        return {"delivery": "reply_started"}

    sender = AsyncMock(side_effect=RuntimeError("配送拒否") if delivery_failure else reply)
    backend = Mock(send_message=sender)
    async with manager.AgentsServerManager() as owner:
        monkeypatch.setattr(owner, "_backend", Mock(return_value=backend))
        await owner._advance_child_session_wait(session)  # noqa: SLF001
        assert session.result_contract_recovery_consumed
        assert sender.await_count == 1
        if not delivery_failure:
            children["live_child_session_ids"] = {"child-running", "child-completed"}
            children["terminal_child_session_ids"] = set()
        assert {name: getattr(session, name) for name in children} == children
        if delivery_failure:
            assert session.agent_message == message and session.status == "completed"
            assert "配送拒否" in str(session.error) and "resultContract" in str(session.error)
            assert session.error is not None
            assert session.error["nextAction"] == result_contract.RECOVERY_NEXT_ACTION
        else:
            final = "結果: 完了\n状態: completed" if explore and not role else "状態: completed\n結果: 完了"
            cli_turn.finalize_turn(session, {"status": "completed", "agent_message": final, "error": None})
            assert session.result_available and session.agent_message == final
        await owner._advance_child_session_wait(session)  # noqa: SLF001
        assert sender.await_count == 1
        assert {name: getattr(session, name) for name in children} == children


@pytest.mark.parametrize("backend_type", [antigravity.AntigravityManager, opencode.OpenCodeManager])
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_cli_role_model_change_rejects_public_reply_but_keeps_result_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, backend_type: type[cli_turn.CliTurnManager], stale: bool
) -> None:
    session = _task_session(tmp_path)
    session.engine = backend_type.ENGINE
    session.model_type = "orchestrate" if stale else "execute"
    session.explicit_role_model = False
    session.model = "provider/configured" if session.engine == "opencode" else "configured"
    session.effort = "medium"
    separator = "@" if session.engine == "opencode" else "/"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", f"{session.engine}:{session.model}{separator}{session.effort}")

    async def start(*_args: Any, **kwargs: Any) -> state.SessionState:
        session.turn_seq = kwargs["turn_seq"]
        cli_turn.finalize_turn(session, {"status": "completed", "agent_message": "状態: completed", "error": None})
        return session

    started = AsyncMock(side_effect=start)
    async with manager.AgentsServerManager() as owner:
        backend = backend_type()
        owner.sessions[session.session_id] = session
        monkeypatch.setattr(owner, "_backend", Mock(return_value=backend))
        manager_conversation.use(monkeypatch, owner)
        monkeypatch.setattr(backend, "_start_turn", started)
        message = "続行できない理由: 入力が必要"
        assert result_contract.hold_invalid_result(session, {"status": "completed", "agent_message": message, "error": None})

        await owner._advance_child_session_wait(session)

        assert started.await_count == 1
        assert session.result_contract_recovery_consumed
        recovery_prompt = started.await_args_list[0].args[0]
        started.reset_mock()
        if stale:
            with pytest.raises(agent_calls.Refused, match="--handoff-from"):
                await agent_calls.call(
                    "send_message", {"session_id": session.session_id, "prompt": recovery_prompt, "result_recovery": True}
                )
            started.assert_not_awaited()
        else:
            await agent_calls.call("send_message", {"session_id": session.session_id, "prompt": "別の依頼"})
            started.assert_awaited_once()


@pytest.mark.parametrize("backend_type", [antigravity.AntigravityManager, opencode.OpenCodeManager])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("outcome", ["completed", "late_error", "kill", "start_error"])
async def test_cli_result_recovery_is_reserved_before_waiting_for_delivery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, backend_type: type[cli_turn.CliTurnManager], outcome: str
) -> None:
    session = _task_session(tmp_path)
    session.engine = backend_type.ENGINE
    session.model_type = "orchestrate"
    session.explicit_role_model = False
    preparing = asyncio.Event()
    second_entered = asyncio.Event()
    release = asyncio.Event()
    final = "状態: completed\n結果: 修復済み"

    async def start(*_args: Any, **kwargs: Any) -> state.SessionState:
        if outcome == "start_error":
            raise RuntimeError("回復ターンの起動に失敗")
        session.turn_seq = kwargs["turn_seq"]
        cli_turn.finalize_turn(session, {"status": "completed", "agent_message": final, "error": None})
        return session

    started = AsyncMock(side_effect=start)
    async with manager.AgentsServerManager() as owner:
        backend = backend_type()
        owner.sessions[session.session_id] = session
        monkeypatch.setattr(owner, "_backend", Mock(return_value=backend))
        monkeypatch.setattr(backend, "_start_turn", started)
        send = owner._send_with_resources
        preparations = []

        async def blocked_send(*args: Any, **kwargs: Any) -> manager_types.BackendReply:
            preparations.append(session.turn_seq)
            preparing.set()
            await release.wait()
            response = await send(*args, **kwargs)
            if outcome == "late_error":
                raise RuntimeError("後処理の応答を失った")
            return response

        monkeypatch.setattr(owner, "_send_with_resources", blocked_send)
        assert result_contract.hold_invalid_result(
            session, {"status": "completed", "agent_message": "続行できない理由: 入力が必要", "error": None}
        )

        async def observe_again() -> None:
            second_entered.set()
            await owner._advance_child_session_wait(session)

        async with asyncio.TaskGroup() as group:
            group.create_task(owner._advance_child_session_wait(session))
            await preparing.wait()
            group.create_task(observe_again())
            await second_entered.wait()
            if outcome == "kill":
                killed = await owner.kill(session.session_id)
                assert killed["status"] == "interrupted"
            release.set()

        if outcome == "kill":
            started.assert_not_awaited()
            assert session.status == "interrupted" and session.error is None
        elif outcome == "start_error":
            started.assert_awaited_once()
            assert session.status == "completed"
            assert session.error is not None and "回復ターンの起動に失敗" in session.error["message"]
        else:
            started.assert_awaited_once()
            assert session.status == "completed"
            assert session.agent_message == final and session.error is None
        assert preparations == [0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_antigravity_contract_hold_keeps_result_with_pending_child(tmp_path: pathlib.Path) -> None:
    session = _task_session(tmp_path)
    session.agent_message = "続行できない理由: 入力が必要"
    session.live_child_session_ids.add("child")
    message = session.agent_message
    async with antigravity.AntigravityManager() as backend:
        await backend.process_event(session, {"result": {"stopReason": "end_turn"}})
    assert session.result_contract_recovery_pending
    assert session.pending_result is not None and session.pending_result["agent_message"] == message


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_consumption_is_read_from_the_registry(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = _task_session(tmp_path)
    session.status = "completed"
    session.record_turn_completed()
    session.result_contract_recovery_consumed = True
    session.touch()

    legacy_registry.publish_session(session)
    info = session_registry.resolve(session.session_id).resume_info
    assert info is not None and info.result_contract_recovery_consumed


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [False, True])
async def test_task_rechecks_block_once_and_accepts_second_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, external: bool
) -> None:
    session = _task_session(tmp_path)
    message = "続行できない区分: owner_input\n続行できない理由: 委譲元の入力が必要"
    assert result_contract.hold_invalid_result(session, {"status": "completed", "agent_message": message})

    async def reply(current: state.SessionState, prompt: str) -> dict[str, str]:
        assert current is session and "担当内で補える" in prompt
        state.begin_reply(current, preserve_waits=True)
        return {"delivery": "reply_started"}

    backend = Mock(send_message=AsyncMock(side_effect=reply))
    async with manager.AgentsServerManager() as owner:
        monkeypatch.setattr(owner, "_backend", Mock(return_value=backend))
        await owner._advance_child_session_wait(session)  # noqa: SLF001
    backend.send_message.assert_awaited_once()
    result: dict[str, Any] = {"status": "completed", "agent_message": message if external else "状態: completed"}
    assert not result_contract.hold_invalid_result(session, result)
    assert result["status"] == "completed" and "error" not in result


@pytest.mark.parametrize("kind", ["delegate", "write"])
def test_unmarked_freeform_is_delivered_with_a_note_after_one_recovery(kind: state.LaunchKind, tmp_path: pathlib.Path) -> None:
    session = state.SessionState("free", str(tmp_path), prompt="自由本文", launch_kind=kind)
    message = "まだ実施していない"
    result: dict[str, Any] = {"status": "completed", "agent_message": message}
    assert result_contract.hold_invalid_result(session, result)
    session.result_contract_recovery_consumed = True
    assert not result_contract.hold_invalid_result(session, result)
    assert result["status"] == "completed" and result["agent_message"] == message
    assert result["error"]["resultContract"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_each_instruction_gets_one_retry(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_toolkit._agents_server.manager_send.launch_requests.reject_stale_role_reply", AsyncMock())
    session = _task_session(tmp_path)

    async def reply(current: state.SessionState, prompt: str) -> dict[str, object]:
        previous = current.previous_result()
        state.begin_reply(current, preserve_waits=True)
        return {"delivery": "reply_started", "previous_result": previous}

    sender = AsyncMock(side_effect=reply)
    backend = Mock(send_message=sender)
    async with manager.AgentsServerManager() as owner:
        monkeypatch.setattr(owner, "_backend", Mock(return_value=backend))
        owner.sessions[session.session_id] = session

        def finish(message: str) -> None:
            cli_turn.finalize_turn(session, {"status": "completed", "agent_message": message, "error": None})

        finish("不正")
        await owner._advance_child_session_wait(session)
        assert session.result_contract_recovery_consumed
        finish("状態: completed\n結果: 完了")
        assert session.result_available
        await owner._deliver_message(session.session_id, "次の指示")
        finish("不正")
        await owner._advance_child_session_wait(session)
        assert sender.await_count == 3
        finish("再び不正")
        assert session.status == "completed" and "resultContract" in session.error
        owner.sessions.pop(session.session_id)


def test_external_wait_is_returned_as_is_after_every_followup(tmp_path: pathlib.Path) -> None:
    session = _task_session(tmp_path)
    for reply in ("続行できない区分: external_wait", "別件は完了\n続行できない区分: external_wait"):
        message = f"{reply}\n続行できない理由: 冷却の期限待ち"
        result = {"status": "completed", "agent_message": message, "error": None}
        assert not result_contract.hold_invalid_result(session, result)
        assert result["agent_message"] == message and result["error"] is None
        state.begin_reply(session)
