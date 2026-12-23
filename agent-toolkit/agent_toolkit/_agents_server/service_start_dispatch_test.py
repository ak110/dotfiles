from __future__ import annotations

import asyncio
import errno
import logging
import pathlib
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import admission, mcp_tools, service_force, service_rpc, service_session_local
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_handoff_test import _public_service
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import runtime_environment
from agent_toolkit._common.next_action import ActionableError


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("recovered-identity", "started"),
        ("real-registered-start", "started"),
        ("before-dispatch", "failed"),
        ("after-creation", "unknown"),
        ("indeterminate-result", "unknown"),
        ("forward-response-lost", "unknown"),
        ("reservation-write-failed", "failed"),
        ("invalid-start-input", "failed"),
        ("admission-failure-before-start", "failed"),
        ("missing-task-document", "failed"),
        ("incompatible-start-option", "failed"),
        ("empty-shell-command", "failed"),
        ("empty-shell-summary", "failed"),
        ("invalid-sdk-mode", "failed"),
        ("after-created-actionable-error", "unknown"),
        ("post-start-stop-not-confirmed", "unknown"),
    ],
)
async def test_start_submit_classifies_observed_dispatch_boundary(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    expected: str,
) -> None:
    service = _public_service(tmp_path, monkeypatch)
    service.target["epoch"] = service.gate.current["epoch"] = 1
    calls: list[tuple[str | None, str | None]] = []
    env = (
        {"CLAUDE_CODE_SESSION_ID": "actual-launcher"}
        if case != "before-dispatch"
        else {"AGENT_TOOLKIT_STATUS_HOST_SESSION": "actual-launcher"}
    )
    if case != "before-dispatch":
        env["AGENT_TOOLKIT_OWNER_SESSION"] = "actual-root"
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    caller = runtime_environment.CallerContext(env, tmp_path, connection_id="replaced-connection")
    request_id = str(uuid.uuid4())
    forwarded: list[str] = []
    if case == "forward-response-lost":

        def current():
            bound = runtime_environment.current()
            if bound is not None and bound.connection_id is None:
                return {**service.target, "generation": "remote-test", "epoch": 2}
            return service.target

        async def lost_forward(_target, method, params, _context):
            assert method == "public_call"
            forwarded.append(params.name)
            raise ConnectionError("転送先の応答を喪失")

        monkeypatch.setattr(service, "_current", current)
        monkeypatch.setattr(service_rpc, "forward_tool_call", lost_forward)

    if case == "reservation-write-failed":

        def reservation_write_failed(*_args):
            raise OSError(errno.ENOSPC, "隔離環境で起動票へ書き込めない")

        monkeypatch.setattr(service_force, "_store_pending_launch", reservation_write_failed)

    async def fail_after_child(tool, _arguments):
        assert tool == "start"
        manager = mcp_tools._manager()
        calls.append((manager.launcher_session_id(), manager.status_owner()[0]))
        manager.sessions["made-child"] = SessionState("made-child", str(tmp_path))
        raise ActionableError("子の生成後に失敗", next_action="子を照会する")

    async def dispatch(_context, params):
        if case == "post-start-stop-not-confirmed" and params.name == "kill":
            return CallToolResult(content=[], structured_content={"status": "running"})
        assert params.name == "start"
        manager = mcp_tools._manager()
        calls.append((manager.launcher_session_id(), manager.status_owner()[0]))
        if case == "after-creation":
            manager.sessions["made-child"] = SessionState("made-child", str(tmp_path))
            raise AssertionError("起動応答の生成に失敗")
        if case == "post-start-stop-not-confirmed":
            manager.sessions["made-child"] = SessionState("made-child", str(tmp_path))
            monkeypatch.setattr(service_session_local, "_launch_fence", lambda *_args: {"isolated-fence": "changed"})
        data = {} if case == "indeterminate-result" else {"session_id": "made-child"}
        return CallToolResult(content=[], structured_content=data)

    preflight_errors = {
        "invalid-start-input": "prompt must be a non-empty string",
        "admission-failure-before-start": "起動許可票を取得できない",
        "missing-task-document": "missing.subagent.md",
        "incompatible-start-option": "handoff_record_onlyにはhandoff_fromが必要です",
        "empty-shell-command": "command must be a non-empty string",
        "empty-shell-summary": "summary_policy must be a non-empty string",
        "invalid-sdk-mode": "1 validation error for startArguments",
    }
    compare_sync = {
        "missing-task-document",
        "incompatible-start-option",
        "empty-shell-command",
        "empty-shell-summary",
        "invalid-sdk-mode",
    }
    if case == "after-created-actionable-error":
        monkeypatch.setattr(mcp_tools.mcp, "call_tool", fail_after_child)
    elif case not in preflight_errors and case != "real-registered-start":
        monkeypatch.setattr(mcp_tools.mcp, "_call_registered_tool", dispatch)

    if case == "real-registered-start":

        async def started(manager, _model_type, _prompt, _cwd, **_kwargs):
            calls.append((manager.launcher_session_id(), manager.status_owner()[0]))
            return {"session_id": "made-child", "status": "running", "label": "隔離試験"}

        monkeypatch.setattr(AgentsServerManager, "start", started)

    if case == "admission-failure-before-start":

        async def no_admission(*_args, **_kwargs):
            calls.append(("admission", "pre-start"))
            raise ActionableError("起動許可票を取得できない", next_action="許可の状態を確かめる")

        monkeypatch.setattr(admission, "acquire", no_admission)
    if case in preflight_errors:

        async def forbid_generation(*_args, **_kwargs):
            pytest.fail("担当生成へ入ってはいけない")

        monkeypatch.setattr(AgentsServerManager, "_start_until_initialized", forbid_generation)
        if case in compare_sync:
            monkeypatch.setattr(AgentsServerManager, "start", forbid_generation)
            monkeypatch.setattr(AgentsServerManager, "start_handoff", forbid_generation)

    arguments = {
        "mode": "explore",
        "cwd": str(tmp_path),
        "prompt": "" if case == "invalid-start-input" else "隔離試験",
    }
    if case == "missing-task-document":
        arguments = {"mode": "task", "cwd": str(tmp_path), "subagent_md_path": str(tmp_path / "missing.subagent.md")}
    elif case == "incompatible-start-option":
        arguments["handoff_record_only"] = True
    elif case == "invalid-sdk-mode":
        arguments["mode"] = "explroe"
    elif case in {"empty-shell-command", "empty-shell-summary"}:
        arguments = {
            "mode": "shell",
            "cwd": str(tmp_path),
            "command": " " if case == "empty-shell-command" else "echo isolated",
            "summary_policy": " " if case == "empty-shell-summary" else "隔離試験",
        }

    async with service.managers:
        with runtime_environment.bind(caller):
            submit = CallToolRequestParams(
                name="start_submit",
                arguments={
                    "request_id": request_id,
                    "arguments": arguments,
                },
            )
            receipt = await service.call_tool(None, submit)
            # 担当の行を作る前に終わった起動は、受付の応答が結果を示す。  # pyfltr: allow-comment
            assert receipt.structured_content["request_status"] in {"pending", expected}
            await asyncio.gather(*service.start_requests.tasks)
            status = await service.call_tool(
                None, CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
            )
            assert (await service.call_tool(None, submit)).structured_content == status.structured_content
            result = status.structured_content
            if case in compare_sync:
                refused = await service.call_tool(None, CallToolRequestParams(name="start", arguments=arguments))
                assert refused.is_error and preflight_errors[case] in refused.content[0].text
                assert "stage=" not in refused.content[0].text
                if result["request_status"] == "failed":
                    assert result["diagnostics"][0].split(": ", 1)[1].splitlines()[0] == refused.content[0].text.splitlines()[0]
            elif case == "real-registered-start":
                direct = await service.call_tool(None, CallToolRequestParams(name="start", arguments=arguments))
                assert not direct.is_error and direct.structured_content["session_id"] == result["session_id"] == "made-child"
        if case in {"after-creation", "after-created-actionable-error", "post-start-stop-not-confirmed"}:
            assert "made-child" in service.managers.conversations["actual-launcher"].manager.sessions
            service.managers.conversations["actual-launcher"].manager.sessions.clear()
        assert result["request_status"] == expected
        if case in preflight_errors:
            assert service.managers.conversations["actual-launcher"].manager.sessions == {}
            admission_failed = case == "admission-failure-before-start"
            stage = "launch_admission" if admission_failed else "start_schema" if case == "invalid-sdk-mode" else "start_inputs"
            assert calls == ([("admission", "pre-start")] if admission_failed else [])
            assert f"stage={stage} (" in result["diagnostics"][0]
            assert preflight_errors[case] in result["diagnostics"][0]
            if case in {"invalid-start-input", "admission-failure-before-start", "incompatible-start-option"}:
                assert "(ActionableError)" in result["diagnostics"][0]
        elif case == "reservation-write-failed":
            assert calls == [] and "stage=launch_ticket" in result["diagnostics"][0]
        elif case == "before-dispatch":
            assert calls == []
            assert "stage=caller_scope" in result["diagnostics"][0]
        elif case == "forward-response-lost":
            assert calls == [] and forwarded == ["start"] and service.managers.conversations == {}
        elif case == "real-registered-start":
            assert calls == [("actual-launcher", "actual-root")] * 2
            assert not any("stage=caller_scope" in item.getMessage() for item in caplog.records)
        else:
            assert calls == [("actual-launcher", "actual-root")]
        if expected == "unknown":
            assert "同じ要求ID" in result["next_action"]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actionable", "connected", "fixed_reason", "thread", "resolution"),
    [
        (True, True, "actionable_error", None, "identifier_present=True native_codex=False"),
        (False, False, "unexpected_error", None, "identifier_present=False native_codex=False"),
        (True, True, "actionable_error", "fixture-thread", "identifier_present=True native_codex=True"),
        (False, True, "unexpected_error", "../fixture-invalid", "identifier_present=unconfirmed native_codex=unconfirmed"),
    ],
)
async def test_sync_caller_scope_logs_only_fixed_metadata(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    actionable: bool,
    connected: bool,
    fixed_reason: str,
    thread: str | None,
    resolution: str,
) -> None:
    service = _public_service(tmp_path, monkeypatch)
    detail = f"fixture error {tmp_path / 'private-fixture'}"
    error = ActionableError(detail, next_action="隔離試験") if actionable else RuntimeError(detail)
    scope = MagicMock()
    scope.__aenter__ = AsyncMock(side_effect=error)
    monkeypatch.setattr(service.managers, "scope", lambda _params: scope)
    dispatch = AsyncMock()
    monkeypatch.setattr(mcp_tools.mcp, "_call_registered_tool", dispatch)

    env = {"UNRELATED_ENV": "fixture-other"}
    if connected:
        env["CLAUDE_CODE_SESSION_ID"] = "fixture-caller"
        env["CODEX_THREAD_ID"] = "fixture-codex"
    caller = runtime_environment.CallerContext(env, tmp_path, connection_id="fixture-connection" if connected else None)
    params = CallToolRequestParams.model_validate(
        {"name": "start", "arguments": {"prompt": "fixture-prompt"}, "_meta": {"threadId": thread}}
    )
    result = await service._call_local(None, params, caller)
    expected = service_session_local.pre_start_failure(error, stage="caller_scope")
    assert result.model_dump() == expected.model_dump()
    dispatch.assert_not_awaited()
    assert not service.managers.conversations

    (record,) = [item for item in caplog.records if "stage=caller_scope" in item.getMessage()]
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    expected_keys = "CLAUDE_CODE_SESSION_ID,CODEX_THREAD_ID" if connected else "-"
    assert record.getMessage() == (
        "ローカルの起動処理を呼ぶ前に失敗しました: stage=caller_scope tool=start "
        f"reason={fixed_reason} trusted_top_level=unconfirmed connection_present={connected} "
        f"identity_keys={expected_keys} {resolution}"
    )
    assert "fixture-" not in caplog.text
    for private in ("fixture-caller", "fixture-other", "fixture-connection", "fixture-prompt", str(tmp_path)):
        assert private not in caplog.text


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_sync_start_rejects_invalid_owner_without_falling_back_to_process_root(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = _public_service(tmp_path, monkeypatch)
    dispatch = AsyncMock()
    monkeypatch.setattr(mcp_tools.mcp, "_call_registered_tool", dispatch)
    caller = runtime_environment.CallerContext(
        {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "ANTIGRAVITY_CONVERSATION_ID": "fixture-conversation",
            "AGENT_TOOLKIT_OWNER_SESSION": "../fixture-owner",
        },
        tmp_path,
    )
    params = CallToolRequestParams(name="start", arguments={"prompt": "fixture-prompt"})
    async with service.managers:
        with runtime_environment.bind(caller):
            result = await service._call_local(None, params, caller)
        assert result.is_error
        assert "stage=caller_scope (ActionableError)" in result.content[0].text
        assert "呼出元の会話と状態を所有するrootの組を特定できません" in result.content[0].text
        assert not service.managers.conversations
        dispatch.assert_not_awaited()
    assert "identifier_present=True native_codex=False" in caplog.text
    assert "fixture-" not in caplog.text
