from __future__ import annotations

import os
from collections.abc import Mapping

from agent_toolkit._atk import run_skill_state
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi.constants import QUESTION_TYPE_POST_APPROVAL, QUESTION_TYPE_REPORT, WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import delegated_session, session_state
from agent_toolkit._common.rejection import Check

_AUTONOMOUS_SOURCES = ("process-loop", "process-loop-audit", "process-wi", "run-skill")
_AUTONOMOUS_SCOPES = ("agent-toolkit:process-loop", "agent-toolkit:process-wi")
_REVIEW_KEY = "question_review"
_REVIEW_NEXT_ACTION = (
    "`agent-toolkit:draft-wi/references/draft-uwi.md`「自律モードの質問を保存する前に」に従い、"
    "判定と理由をこの問いのfrontmatterへ記す。担当が判定できなかった場合はその理由を記す"
)


def _autonomous(source: str | None, scope: str | None, metadata: Mapping[str, object]) -> bool:
    if source in _AUTONOMOUS_SOURCES or metadata.get("source") in _AUTONOMOUS_SOURCES:
        return True
    for value in (scope, metadata.get("scope")):
        if isinstance(value, str) and value.split() and value.split()[0] in _AUTONOMOUS_SCOPES:
            return True
    if os.environ.get(run_skill_state.RUN_ID_ENV):
        return True
    sessions = (
        delegated_session.current_conversation_session_id(os.environ),
        delegated_session.owner_session_id(os.environ),
    )
    return any(session and session_state.read_state(session).get(session_state.PROCESS_WI_STATE_KEY) for session in sessions)


def validate_question_review(
    metadata: Mapping[str, object],
    *,
    entry_type: str,
    question_type: str | None,
    source: str | None,
    scope: str | None,
) -> None:
    if (
        entry_type != WI_TYPE_UWI
        or not is_agent_environment()
        or question_type in (QUESTION_TYPE_REPORT, QUESTION_TYPE_POST_APPROVAL)
        or not _autonomous(source, scope, metadata)
    ):
        return
    record = metadata.get(_REVIEW_KEY)
    if isinstance(record, dict) and set(record) == {"status", "reason"}:
        status = record.get("status")
        reason = record.get("reason")
        if status in ("ask_user", "unavailable") and isinstance(reason, str) and reason.strip():
            return
    raise WebInputError(
        Check.MISTAKE.explain("自律モードの質問に、保存できる判定の記録（question_review）がありません"),
        next_action=_REVIEW_NEXT_ACTION,
    )
