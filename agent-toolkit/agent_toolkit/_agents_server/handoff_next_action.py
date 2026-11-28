from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import codex_resume_state, engine_availability
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._agents_server.tool_descriptions import HANDOFF_MODEL_INPUTS


def _availability_failure(engine: str, status: str, error: Any) -> bool:
    session = SessionState(session_id="handoff", cwd="", engine=engine, status=status, error=error)
    if engine in {"agy", "opencode"}:
        return engine_availability.failure_error(session) is not None
    if engine not in {"claude", "codex"}:
        return False

    def model_rejected(value: Mapping[str, Any]) -> str | None:
        if engine == "codex" and engine_availability.rejected_parameter(value) == "model":
            return engine_availability.ENGINE_MODEL_REJECTED_REASON
        return None

    return engine_availability.unavailable_reason(session, other_reason=model_rejected) is not None


def result_next_action(result: Mapping[str, Any]) -> str | None:
    engine = str(result.get("engine", ""))
    status = str(result.get("status", ""))
    error = result.get("error")
    if (
        engine == "codex"
        and status == "failed"
        and isinstance(error, dict)
        and error.get("codexErrorInfo") == codex_resume_state.WRITER_CONFLICT
    ):
        return codex_resume_state.WRITER_CONFLICT_NEXT_ACTION
    if not _availability_failure(engine, status, error) and not (
        engine == "codex" and codex_resume_state.handoff_failure(status, error)
    ):
        return None
    session_id = result.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    if engine == "codex" and codex_resume_state.precompact_handoff(error):
        return codex_resume_state.precompact_next_action(session_id)
    identifier = json.dumps(session_id, ensure_ascii=False)
    return f'`start`へ`{{"handoff_from": {identifier}}}`を渡して引き継ぐ。{HANDOFF_MODEL_INPUTS}'
