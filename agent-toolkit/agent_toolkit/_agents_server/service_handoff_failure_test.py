"""後任を作る前の失敗を、引き継ぎの記録に確定して同じ前任からやり直せることを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import launch_admission, session_handoff
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_handoff_test import _caller, _public_service
from agent_toolkit._atk import config
from agent_toolkit._common import runtime_environment, session_registry, usage_observation
from agent_toolkit._testing.agents_server_support import _complete, _manager_with_fake

_KEY = "Xy12dummy-value-34Zw"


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
