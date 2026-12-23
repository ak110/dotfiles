"""後任を作る前の失敗を、引き継ぎの記録に確定して同じ前任からやり直せることを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import admission, launch_admission, session_handoff
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_handoff_test import _caller, _public_service
from agent_toolkit._atk import config
from agent_toolkit._common import runtime_environment, session_registry, usage_observation
from agent_toolkit._testing.agents_server_support import _complete, _manager_with_fake

_KEY = "Xy12dummy-value-34Zw"


type _Call = Callable[..., Awaitable[CallToolResult]]


async def _finished_predecessor(service: Any, manager: Any, caller: Any, tmp_path: Path) -> tuple[_Call, str]:
    """前任を起動して終わらせ、同じ呼出元の操作と前任のIDを返す。  pyfltr: allow-comment"""

    async def call(name: str, **arguments: Any) -> CallToolResult:
        with runtime_environment.bind(caller):
            result = await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))
        assert isinstance(result, CallToolResult)
        return result

    record = tmp_path / "handoff.md"
    record.write_text("検証済みの成果と残る作業", encoding="utf-8")
    initial = await call("start", mode="explore", prompt=f"作業\n引き継ぎ記録先: {record}", cwd=str(tmp_path))
    assert initial.structured_content is not None, initial.content
    predecessor = initial.structured_content["session_id"]
    _complete(manager.sessions[predecessor])
    session_registry.publish(
        predecessor,
        state=session_registry.PublicationState.RESULT_COMPLETED,
        turn_seq=1,
        state_root=service.directory.parent.parent,
    )
    return call, predecessor


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "expected"),
    [("admission", "failed"), ("label", "failed"), ("extraction", "failed"), ("backend", "unknown")],
)
async def test_failure_before_the_successor_exists_allows_one_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, expected: str
) -> None:
    """予約の後の失敗のうち、後任の未作成が確かなものだけを再試行できる失敗にし、理由を残す。  pyfltr: allow-comment

    2026-12-22、利用枠の観測DBのロックで後任を作れなかった引き継ぎが、診断のない`unknown`のまま約45分止まった。
    """
    service = _public_service(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "first", "high")])
    async with _manager_with_fake("claude") as (manager, backend):
        caller = _caller(tmp_path, "parent")
        service.managers.conversations["parent"] = Conversation(manager, caller)

        call, predecessor = await _finished_predecessor(service, manager, caller, tmp_path)

        locked = usage_observation._DatabaseLockedError(f"利用枠の観測DBを開けません: database is locked; api_key={_KEY}")

        def fail(*_args: Any, **_kwargs: Any) -> Any:
            raise locked

        async def fail_async(*_args: Any, **_kwargs: Any) -> Any:
            raise locked

        handoff = {"handoff_from": predecessor, "handoff_record_only": True}
        with pytest.MonkeyPatch.context() as broken:
            if stage == "admission":
                broken.setattr(launch_admission, "check", fail_async)
            elif stage == "label":
                broken.setattr(session_handoff, "successor_label", fail)
            elif stage == "extraction":
                broken.setattr(session_handoff, "prepare_prompt", fail)
            else:
                broken.setattr(backend, "start", fail_async)
            assert (await call("start", **handoff)).is_error

        request_id = f"handoff-{predecessor}"
        # 同じ要求IDの照会は、何度でも同じ状態と理由を返す。  # pyfltr: allow-comment
        for _ in range(2):
            status = (await call("start_status", request_id=request_id)).structured_content
            assert status is not None and status["request_status"] == expected
            diagnostics = "\n".join(status["diagnostics"])
            assert "database is locked" in diagnostics and _KEY not in diagnostics
            if expected == "failed":
                assert "stage=" in diagnostics and "_DatabaseLockedError" in diagnostics

        launched = len(backend.start_calls)
        retried = await call("start", **handoff, handoff_retry_failed=request_id)
        assert retried.is_error == (expected == "unknown"), retried.content
        assert len(backend.start_calls) == launched + (expected == "failed")
        repeated = await call("start", **handoff, handoff_retry_failed=request_id)
        assert repeated.is_error and len(backend.start_calls) == launched + (expected == "failed")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_handoff_waits_only_for_a_slot_and_can_be_retried_when_none_frees_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """交代は負荷では待たず、枠の空きを待つ上限に達したら、理由の分かる再試行できる失敗になる。  pyfltr: allow-comment"""
    service = _public_service(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "first", "high")])
    async with _manager_with_fake("claude") as (manager, backend):
        caller = _caller(tmp_path, "parent")
        service.managers.conversations["parent"] = Conversation(manager, caller)
        requests: list[tuple[bool, float | None]] = []
        full = {"value": False}
        acquire = admission.acquire

        async def observed(
            *args: Any, new: bool = False, wait_limit: float | None = None, **kwargs: Any
        ) -> admission.Admission:
            requests.append((new, wait_limit))
            if full["value"]:
                raise admission.AdmissionTimeout(230, "agents_concurrency=1")
            return await acquire(*args, new=new, wait_limit=wait_limit, **kwargs)

        monkeypatch.setattr(admission, "acquire", observed)

        call, predecessor = await _finished_predecessor(service, manager, caller, tmp_path)
        handoff = {"handoff_from": predecessor, "handoff_record_only": True}
        full["value"] = True
        refused = await call("start", **handoff)
        assert refused.is_error and "担当を起動していない: agents_concurrency=1" in str(refused.content)
        request_id = f"handoff-{predecessor}"
        status = (await call("start_status", request_id=request_id)).structured_content
        assert status is not None and status["request_status"] == "failed"
        full["value"] = False
        retried = await call("start", **handoff, handoff_retry_failed=request_id)
        assert not retried.is_error, retried.content
        assert len(backend.start_calls) == 2
    wait = admission.START_WAIT_SECONDS
    assert requests == [(True, wait), (False, wait), (False, wait)]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", [False, True])
async def test_submitted_start_keeps_its_turn_past_the_limit_of_awaited_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff: bool
) -> None:
    """受付だけを先に返した起動は、待つ上限で失敗にせず、空いた時に始める。  pyfltr: allow-comment"""
    service = _public_service(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "first", "high")])
    async with _manager_with_fake("claude") as (manager, backend):
        caller = _caller(tmp_path, "parent")
        service.managers.conversations["parent"] = Conversation(manager, caller)
        call, predecessor = await _finished_predecessor(service, manager, caller, tmp_path)
        launched = len(backend.start_calls)
        monkeypatch.setattr(session_handoff, "prepare_prompt", lambda *_a, **_kw: "前任からの引き継ぎ")
        working = 1
        monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "agents_concurrency=1"))
        monkeypatch.setattr(admission, "observe", lambda *_a, **_kw: admission.Observation(working, 0, 0))
        monkeypatch.setattr(admission, "POLL_SECONDS", 0.01)
        monkeypatch.setattr(admission, "START_WAIT_SECONDS", 0.1)
        new = {"mode": "explore", "prompt": "調べる", "cwd": str(tmp_path)}
        request_id = f"handoff-{predecessor}" if handoff else str(uuid.uuid4())
        await call("start_submit", request_id=request_id, arguments={"handoff_from": predecessor} if handoff else new)
        await asyncio.sleep(0.5)

        async def status() -> Any:
            return ((await call("start_status", request_id=request_id)).structured_content or {})["request_status"]

        assert await status() == "pending" and len(backend.start_calls) == launched
        refused = await call("start", **new)
        assert refused.is_error and "担当を起動していない" in str(refused.content)
        working = 0
        async with asyncio.timeout(20):
            while await status() == "pending":
                await asyncio.sleep(0.01)
        assert await status() == "started" and len(backend.start_calls) == launched + 1
