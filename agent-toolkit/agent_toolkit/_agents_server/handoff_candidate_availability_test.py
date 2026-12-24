from __future__ import annotations

import datetime
import json
from typing import Any

import pytest

from agent_toolkit._agents_server import adoption, antigravity, cli_turn, handoff_next_action, opencode, session_handoff, state
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._common import session_registry
from agent_toolkit._testing import legacy_registry

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_SESSION_ID = "019900aa-bbbb-7ccc-8ddd-eeeeeeeeeeee"


def _error(engine: str, kind: str) -> dict[str, Any]:
    if kind == "general":
        return {"message": "TimeoutError"}
    if kind == "quota" and engine == "agy":
        resets_at = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)).isoformat()
        return {"message": "Individual quota reached.", "usageLimit": {"resetsAt": resets_at}}
    if kind == "quota":
        body = {"name": "APIError", "data": {"message": "Rate limit exceeded", "statusCode": 429, "isRetryable": True}}
        return {"message": json.dumps(body)}
    return {"message": json.dumps({"error": {"param": "model", "message": "model_not_found"}})}


async def _observe(manager: Any, session: state.SessionState, timing: str) -> None:
    if timing not in {"text", "tool"}:
        return
    if session.engine == "opencode":
        payload: dict[str, Any] = (
            {"type": "text", "part": {"text": "途中の本文"}}
            if timing == "text"
            else {"type": "tool_use", "part": {"tool": "bash", "state": {"input": {"command": "ls"}}}}
        )
        await manager.process_event(session, payload)
    else:
        update: dict[str, Any] = (
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "途中の本文"}}
            if timing == "text"
            else {"sessionUpdate": "tool_call"}
        )
        await manager._update(session, {"sessionId": session.session_id, "update": update})
    assert session.model_output_observed
    assert (session.agent_message != "") is (timing == "text")


def _restored(session: state.SessionState) -> state.SessionResumeState:
    legacy_registry.publish(
        session.session_id,
        state=legacy_registry.PublicationState.RESULT_FAILED,
        engine=session.engine,
        cwd=session.cwd,
        model=session.model,
        effort=session.effort,
        model_type=session.model_type,
        turn_seq=session.turn_seq,
        launch_info=session_registry.LaunchInfo.of(session),
    )
    legacy_registry.release(session.session_id, reason="stopped")
    info = session_registry.resolve(session.session_id).resume_info
    assert info is not None
    restored = adoption._resume_state(session.session_id, info)
    assert restored.error is None
    return restored


@pytest.mark.parametrize("engine", ["agy", "opencode"])
@pytest.mark.parametrize("kind", ["general", "quota", "rejection"])
@pytest.mark.parametrize("timing", ["before", "text", "tool", "second_turn"])
@pytest.mark.asyncio
async def test_handoff_excludes_the_predecessor_candidate_like_a_normal_start(engine: str, kind: str, timing: str) -> None:
    manager_type = antigravity.AntigravityManager if engine == "agy" else opencode.OpenCodeManager
    async with manager_type() as manager:
        session = state.SessionState(
            _SESSION_ID, "/", engine=engine, model="m", effort="medium", model_type="execute", prompt="元の作業"
        )
        session.turn_seq = 2 if timing == "second_turn" else 1
        await _observe(manager, session, timing)
        cli_turn.finalize_turn(
            session, {"status": "failed", "agent_message": session.agent_message, "error": _error(engine, kind)}
        )
        assert session.result_available

    normal = server_manager.AgentsServerManager._unavailable_reason(session)
    live = session_handoff.availability_reason(state.SessionResumeState.from_session(session))
    restored = session_handoff.availability_reason(_restored(session))

    assert (normal is None) is (kind == "general" and timing != "before")
    assert live == normal
    assert restored == normal
    # 結果に無いturnの番号と出力の観測は登録簿から補い、案内も同じ判定にする。  pyfltr: allow-comment
    result = {"session_id": session.session_id, "engine": engine, "status": "failed", "error": _error(engine, kind)}
    assert (handoff_next_action.result_next_action(result) is not None) is (normal is not None)
