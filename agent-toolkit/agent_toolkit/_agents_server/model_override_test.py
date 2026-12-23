from __future__ import annotations

import datetime
import pathlib
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from agent_toolkit._agents_server import backends, launch_requests, mcp_tools, session_handoff
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _complete,
    _manager_with_fake,
    _observed_input_params,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_MODEL = "codex:explicit/high"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["task", "delegate", "handoff"])
async def test_configured_review_candidate_can_be_selected_without_override(monkeypatch, tmp_path, route):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_FAST_MODEL", "claude:sonnet/high,claude:haiku/medium")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "claude:opus/high")
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda predecessor: predecessor.prompt)
    inputs: dict[str, object] = {"cwd": str(tmp_path), "model_type": "claude:haiku/medium"}
    async with _manager_with_fake("claude") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        if route == "task":
            role = "external-write-review"
            inputs.update(subagent_md_path=role, extra_params=_observed_input_params(f"{role}.subagent.md", tmp_path))
        else:
            inputs.update(mode="delegate", prompt="レビューする")
        if route == "handoff":
            started = await mcp_tools.start(cwd=str(tmp_path), mode="delegate", prompt="調査", model_type="review_fast")
            child = manager.sessions[started["session_id"]]
            _complete(child, message="残作業")
            inputs = {"handoff_from": child.session_id, "model_type": inputs["model_type"]}
        before = len(backend.start_calls)
        for outside in ("claude:haiku/xhigh", "claude:haiku/medium,claude:unknown/high"):
            with pytest.raises(ToolError, match="候補外の起動"):
                await mcp_tools.mcp.call_tool("start", {**inputs, "model_type": outside})
        if route != "delegate":
            with pytest.raises(ToolError, match="候補外の起動"):
                await mcp_tools.mcp.call_tool("start", {**inputs, "model_type": "claude:opus/high"})
        assert len(backend.start_calls) == before
        accepted = await mcp_tools.mcp.call_tool("start", inputs)
        assert isinstance(accepted, CallToolResult) and accepted.structured_content is not None
        assert manager.sessions[accepted.structured_content["session_id"]].model_override_record is None
        assert backend.start_calls[-1][:2] == ("haiku", "medium")


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "listed"), [("delegate", True), ("explore", False)])
async def test_rejection_lists_the_configured_candidates_that_can_be_passed(monkeypatch, tmp_path, mode, listed):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:sol/medium,claude:opus[1m]/medium")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "claude:opus/high,codex:sol/high")
    async with _manager_with_fake("claude") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        with pytest.raises(ToolError) as raised:
            await mcp_tools.mcp.call_tool(
                "start", {"cwd": str(tmp_path), "mode": mode, "prompt": "レビューする", "model_type": "claude:unknown/high"}
            )
        assert not backend.start_calls
    text = str(raised.value)
    assert "review=codex:sol/medium,claude:opus[1m]/medium" in text
    assert ("execute=claude:opus/high,codex:sol/high" in text) is listed


@pytest.mark.asyncio
async def test_reader_fit_review_accepts_review_candidate_without_override(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "claude:opus/high,claude:sonnet[1m]/medium")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_FAST_MODEL", "claude:haiku/medium")
    role = "reader-fit-review"
    inputs: dict[str, object] = {
        "cwd": str(tmp_path),
        "subagent_md_path": role,
        "extra_params": _observed_input_params(f"{role}.subagent.md", tmp_path),
    }
    async with _manager_with_fake("claude") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        with pytest.raises(ToolError, match="候補外の起動"):
            await mcp_tools.mcp.call_tool("start", {**inputs, "model_type": "claude:haiku/medium"})
        await mcp_tools.mcp.call_tool("start", inputs)
        assert backend.start_calls[-1][:2] == ("opus", "high")
        accepted = await mcp_tools.mcp.call_tool("start", {**inputs, "model_type": "claude:sonnet[1m]/medium"})
        assert isinstance(accepted, CallToolResult) and accepted.structured_content is not None
        assert manager.sessions[accepted.structured_content["session_id"]].model_override_record is None
        assert backend.start_calls[-1][:2] == ("sonnet[1m]", "medium")


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["task", "delegate", "explore"])
async def test_public_start_accepts_user_override_without_conversation_or_wi(tmp_path, monkeypatch, route):
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda predecessor: predecessor.prompt)
    setup: dict[str, object] = {"cwd": str(tmp_path), "model_type": _MODEL, "model_override": "user_instruction"}
    if route == "task":
        setup.update(subagent_md_path="exec", extra_params=_observed_input_params("exec.subagent.md", tmp_path))
    else:
        setup.update(mode=route, prompt="このレビューだけ指定のモデルを使う")
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        first = await mcp_tools.mcp.call_tool("start", setup)
        assert isinstance(first, CallToolResult) and first.structured_content is not None
        child = manager.sessions[first.structured_content["session_id"]]
        _complete(child, message="残作業")
        await launch_requests.reject_stale_role_reply(child)
        second = await mcp_tools.mcp.call_tool("start", {"handoff_from": child.session_id})
        assert isinstance(second, CallToolResult) and second.structured_content is not None
        successor = manager.sessions[second.structured_content["session_id"]]
        assert successor.model == "explicit"
        assert successor.model_override_record is not None
        kind = "delegate" if route == "task" else route
        assert backend.start_calls == [("explicit", "high", kind)] * 2


@pytest.mark.asyncio
async def test_public_handoff_accepts_new_user_override_without_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:configured/medium")
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda predecessor: predecessor.prompt)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        first = await mcp_tools.start(cwd=str(tmp_path), mode="delegate", model_type="review", prompt="依頼")
        _complete(manager.sessions[first["session_id"]], message="残作業")
        await mcp_tools.mcp.call_tool(
            "start", {"handoff_from": first["session_id"], "model_type": _MODEL, "model_override": "user_instruction"}
        )
        assert backend.start_calls == [("configured", "medium", "delegate"), ("explicit", "high", "delegate")]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["delegate", "task", "explore", "handoff"])
async def test_unrecorded_fallback_does_not_start_or_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, route: str
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:configured/high")
    inputs = {"cwd": str(tmp_path), "mode": "delegate", "prompt": "調査"}
    phase = {"task": "execute", "explore": "chores_fast"}.get(route, "review")
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        match route:
            case "task":
                inputs = {
                    "cwd": str(tmp_path),
                    "mode": "task",
                    "subagent_md_path": "exec",
                    "extra_params": _observed_input_params("exec.subagent.md", tmp_path),
                }
            case "explore":
                inputs["mode"] = "explore"
            case "handoff":
                started = await mcp_tools.start(cwd=str(tmp_path), mode="delegate", prompt="調査", model_type="review")
                child = manager.sessions[started["session_id"]]
                _complete(child, message="残作業")
                inputs = {"handoff_from": child.session_id}
                backend.start_calls.clear()
        release = AsyncMock(wraps=backend.release_session)
        monkeypatch.setattr(backend, "release_session", release)
        with pytest.raises(ToolError, match="週間上限.*起動していない"):
            await mcp_tools.mcp.call_tool(
                "start",
                {
                    **inputs,
                    "model_type": _MODEL,
                    "model_override": "fallback_failure",
                    "model_override_evidence": f"phase:{phase}",
                },
            )
        assert not backend.start_calls
        release.assert_not_awaited()


@pytest.mark.asyncio
async def test_dependency_failure_does_not_authorize_override(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:configured/high")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_FAST_MODEL", "codex:configured/high")
    inputs = {"cwd": str(tmp_path), "mode": "delegate", "prompt": "画面の品質を判定する"}
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        original_start = backend.start
        monkeypatch.setattr(
            backend, "start", AsyncMock(side_effect=backends.StartCandidateUnavailable("candidateDependencyUnavailable"))
        )
        with pytest.raises(ToolError, match="no available model candidates"):
            await mcp_tools.mcp.call_tool("start", {**inputs, "model_type": "review"})
        monkeypatch.setattr(backend, "start", original_start)
        fallback = {**inputs, "model_type": _MODEL, "model_override": "fallback_failure"}
        for phase in ("review", "review_fast"):
            with pytest.raises(ToolError, match="週間上限"):
                await mcp_tools.mcp.call_tool("start", {**fallback, "model_override_evidence": f"phase:{phase}"})
        assert not backend.start_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "phase", "another_phase"), [("delegate", "review", "execute"), ("explore", "chores_fast", "chores")]
)
async def test_failed_handoff_does_not_change_phase_without_authority(monkeypatch, tmp_path, mode, phase, another_phase):
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{phase.upper()}_MODEL", "codex:original/high,codex:configured/high")
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{another_phase.upper()}_MODEL", "codex:other/high")
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda predecessor: predecessor.prompt)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        started = await mcp_tools.start(cwd=str(tmp_path), mode=mode, prompt="前の作業", model_type=phase)
        child = manager.sessions[started["session_id"]]
        _complete(child, error={"codexErrorInfo": "serverOverloaded"})
        backend.start_calls.clear()
        release = AsyncMock(wraps=backend.release_session)
        monkeypatch.setattr(backend, "release_session", release)
        for wrong in (another_phase, _MODEL):
            with pytest.raises(ToolError, match="週間上限"):
                await mcp_tools.mcp.call_tool("start", {"handoff_from": child.session_id, "model_type": wrong})
        assert not backend.start_calls
        release.assert_not_awaited()
        await mcp_tools.mcp.call_tool("start", {"handoff_from": child.session_id, "model_type": phase})
        assert backend.start_calls == [("configured", "high", mode)]


@pytest.mark.asyncio
async def test_observation_can_use_configured_phase_but_not_override_it(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_FAST_MODEL", "codex:configured/high")
    inputs = {"cwd": str(tmp_path), "mode": "explore", "prompt": "実機確認"}
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        with pytest.raises(ToolError, match="週間上限.*起動していない"):
            await mcp_tools.mcp.call_tool(
                "start",
                {**inputs, "model_type": "codex:luna/low", "model_override": "observation"},
            )
        assert not backend.start_calls
        accepted = await mcp_tools.mcp.call_tool(
            "start", {**inputs, "model_type": "chores_fast", "model_override": "observation"}
        )
        assert isinstance(accepted, CallToolResult) and accepted.structured_content is not None
        assert "warnings" not in accepted.structured_content
        assert backend.start_calls == [("configured", "high", "explore")]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["weekly", "available", "text", "five_hour", "expired", "other_phase", "other_cwd"])
async def test_public_fallback_checks_weekly_evidence_for_every_candidate(monkeypatch, tmp_path, scenario):
    inputs = {"cwd": str(tmp_path), "mode": "delegate", "prompt": "同じ作業の起動"}
    alternate = tmp_path / "other"
    alternate.mkdir()
    now = datetime.datetime.now(datetime.UTC)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        for candidate in ("configured-a", "configured-b"):
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", f"codex:{candidate}/high")
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_FAST_MODEL", f"codex:{candidate}/high")
            second = candidate.endswith("-b")
            phase = "review_fast" if second and scenario == "other_phase" else "review"
            cwd = str(alternate) if second and scenario == "other_cwd" else str(tmp_path)
            started = await mcp_tools.start(cwd=cwd, mode="delegate", prompt=inputs["prompt"], model_type=phase)
            if second and scenario == "available":
                continue
            session = manager.sessions[started["session_id"]]
            kind = "five_hour" if second and scenario == "five_hour" else "seven_day"
            reset = now + datetime.timedelta(hours=-1 if second and scenario == "expired" else 1)
            session.status = "failed"
            session.error = (
                {"message": "weekly usage limit"}
                if second and scenario == "text"
                else {"codexErrorInfo": "usageLimitExceeded", "usageLimit": {"type": kind, "resetsAt": reset.isoformat()}}
            )
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:configured-a/high,codex:configured-b/high")
        backend.start_calls.clear()
        fallback = {
            **inputs,
            "model_type": _MODEL,
            "model_override": "fallback_failure",
            "model_override_evidence": "phase:review",
        }
        if scenario == "weekly":
            await mcp_tools.mcp.call_tool("start", fallback)
            assert backend.start_calls == [("explicit", "high", "delegate")]
        else:
            with pytest.raises(ToolError, match="週間上限.*起動していない"):
                await mcp_tools.mcp.call_tool("start", fallback)
            assert not backend.start_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("api_status", [429, 529])
async def test_claude_fallback_combines_rejection_and_weekly_report(monkeypatch, tmp_path, api_status):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "claude:sonnet/high")
    inputs = {"cwd": str(tmp_path), "mode": "delegate", "prompt": "作業を再開"}
    async with _manager_with_fake("claude") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        result = await mcp_tools.start(cwd=str(tmp_path), mode="delegate", prompt=inputs["prompt"], model_type="review")
        session = manager.sessions[result["session_id"]]
        session.status = "failed"
        session.error = {"apiErrorStatus": api_status}
        future = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        session.usage_limit = UsageLimitState("rejected", "seven_day_sonnet", int(future.timestamp()))
        backend.start_calls.clear()
        fallback = {
            **inputs,
            "model_type": "claude:haiku/low",
            "model_override": "fallback_failure",
            "model_override_evidence": "phase:review",
        }
        if api_status == 429:
            await mcp_tools.mcp.call_tool("start", fallback)
            assert backend.start_calls == [("haiku", "low", "delegate")]
        else:
            with pytest.raises(ToolError, match="週間上限"):
                await mcp_tools.mcp.call_tool("start", fallback)
            assert not backend.start_calls
