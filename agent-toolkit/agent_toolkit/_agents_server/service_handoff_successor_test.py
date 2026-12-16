from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import state
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_handoff_test import _caller, _public_service
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._atk import config
from agent_toolkit._common import runtime_environment, session_registry
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, _manager_with_fake, install_backend


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("requester", ["same", "reconnected", "other_namespace"])
@pytest.mark.parametrize("concurrent", [False, True])
async def test_handoff_without_child_transfer_starts_one_successor(tmp_path, monkeypatch, requester, concurrent):
    """子を移管しない前任でも、後任は1件だけ起動し、以後の要求は同じ後任IDを示して拒否する。  pyfltr: allow-comment

    2026-11-29、子を移管する準備が成立しない前任で後任の記録が会話のメモリーにも残らず、
    前任の終了結果を回収した後の2回目の要求で後任が2件起動した。
    管理サービスの再接続や別の名前空間からの要求も、前任の登録で同じ判定にする。
    """
    service = _public_service(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "first", "high")])
    async with (
        _manager_with_fake("claude") as (manager, backend),
        _manager_with_fake("claude") as (
            next_manager,
            next_backend,
        ),
    ):
        caller = _caller(tmp_path, "parent")
        service.managers.conversations["parent"] = Conversation(manager, caller)

        async def call(coordinator, name, **arguments):
            with runtime_environment.bind(caller):
                return await coordinator.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))

        handoff = tmp_path / "handoff.md"
        handoff.write_text("残工程", encoding="utf-8")
        initial = await call(service, "start", mode="explore", prompt=f"作業\n引き継ぎ記録先: {handoff}", cwd=str(tmp_path))
        assert not initial.is_error
        predecessor = initial.structured_content["session_id"]
        _complete(manager.sessions[predecessor])
        if requester == "same":
            other = service
        else:
            directory = service.directory if requester == "reconnected" else service.directory.with_name("agents-server-other")
            other = _coordinator(directory, {**service.target, "generation": "next"})
            other.managers.conversations["parent"] = Conversation(next_manager, caller)
            monkeypatch.setattr(other, "_current", lambda: other.target)
            monkeypatch.setattr(other, "_owner", AsyncMock(return_value=None))
            # pyfltr: allow-comment -- 再接続で移した会話の状態から前任を解決する。起動元の照合は既存の認可に任せる。
            next_manager.stopped_sessions[predecessor] = state.SessionResumeState.from_session(manager.sessions[predecessor])
            other.managers.conversations["parent"].started_children.add(predecessor)
        # pyfltr: allow-comment -- 試験のmanagerは登録簿へ公開しないため、管理サービスが公開した前任の終了登録を置く。
        state_root = service.directory.parent.parent
        session_registry.publish(
            predecessor,
            state=session_registry.PublicationState.RESULT_COMPLETED,
            engine="claude",
            cwd=str(tmp_path),
            turn_seq=1,
            launcher_session_id="parent",
            state_root=state_root,
        )

        requests = [call(service, "start", handoff_from=predecessor, handoff_record_only=True)]
        if concurrent:
            requests.append(call(other, "start", handoff_from=predecessor, handoff_record_only=True))
        results = await asyncio.gather(*requests)
        started = [result for result in results if not result.is_error]
        assert len(started) == 1
        successor = started[0].structured_content["session_id"]
        assert session_registry.handoff_successor(predecessor, state_root=state_root) == successor
        assert len(backend.start_calls) + len(next_backend.start_calls) == 2

        for coordinator in (service, other):
            repeated = await call(coordinator, "start", handoff_from=predecessor, handoff_record_only=True)
            assert repeated.is_error
            assert successor in str(repeated.content) and "引き継ぎ済み" in str(repeated.content)
        assert len(backend.start_calls) + len(next_backend.start_calls) == 2
        shown = await call(service, "show", session_id=predecessor)
        assert shown.structured_content["handoff_successor"] == successor


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_handoff_releases_pending_claim_after_excluded_backend_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """START_FAILURE_EXCLUDES_CANDIDATE の失敗で候補なしになった後も pending 予約が残らない。  pyfltr: allow-comment"""
    service = _public_service(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("agy", "gemini-4-neon", "medium")])

    class _FailingAgy(FakeBackend):
        START_FAILURE_EXCLUDES_CANDIDATE = True

        def __init__(self, sessions: dict[str, state.SessionState]) -> None:
            super().__init__(sessions, "agy")
            self.fail = True

        async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
            if self.fail:
                raise RuntimeError("Auto mode is not available")
            return await super().start(*args, **kwargs)

    async with _manager_with_fake("claude") as (manager, _claude):
        agy_backend = _FailingAgy(manager.sessions)
        install_backend(manager, "agy", agy_backend)
        caller = _caller(tmp_path, "parent")
        service.managers.conversations["parent"] = Conversation(manager, caller)

        async def call(name: str, **arguments: Any) -> CallToolResult:
            with runtime_environment.bind(caller):
                result = await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))
            assert isinstance(result, CallToolResult)
            return result

        handoff = tmp_path / "handoff.md"
        handoff.write_text("検証済みの成果と残る作業", encoding="utf-8")
        agy_backend.fail = False
        initial = await call("start", mode="explore", prompt=f"作業\n引き継ぎ記録先: {handoff}", cwd=str(tmp_path))
        assert not initial.is_error
        predecessor = initial.structured_content["session_id"]
        _complete(manager.sessions[predecessor])
        state_root = service.directory.parent.parent
        session_registry.publish(
            predecessor, state=session_registry.PublicationState.RESULT_COMPLETED, turn_seq=1, state_root=state_root
        )

        agy_backend.fail = True
        failed = await call("start", handoff_from=predecessor, handoff_record_only=True)
        assert failed.is_error and "no available model candidates" in str(failed.content)
        reg_file = session_registry.registry_directory(state_root) / f"{predecessor}.json"
        assert "handoff_successor" not in json.loads(reg_file.read_text(encoding="utf-8"))

        second = await call("start", handoff_from=predecessor, handoff_record_only=True)
        assert second.is_error and "別の要求が起動中です" not in str(second.content)

        claim, _ = session_registry.claim_handoff(predecessor, state_root=state_root)
        assert claim == "claimed"
        try:
            busy = await call("start", handoff_from=predecessor, handoff_record_only=True)
            assert busy.is_error and "別の要求が起動中です" in str(busy.content)
        finally:
            session_registry.finish_handoff(predecessor, None, state_root=state_root)
