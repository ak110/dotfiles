from __future__ import annotations

import os
import re
from collections.abc import Mapping

from agent_toolkit._atk import run_skill_state
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi.constants import QUESTION_TYPE_POST_APPROVAL, QUESTION_TYPE_REPORT, WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import agents_db, delegated_session, session_state
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import session_record_format
lazy from agent_toolkit._atk.loop_state import orchestrator_identity
lazy from agent_toolkit._common import message_format, session_record_paths, task_documents

_AUTONOMOUS_SOURCES = ("process-loop", "process-loop-audit", "process-wi", "run-skill")
_AUTONOMOUS_SCOPES = ("agent-toolkit:process-loop", "agent-toolkit:process-wi")
REVIEW_KEY = "question_review"
_REVIEW_ROLE = "uwi-question-review"
_POLICY_CONFIRMATION_SOURCE = "glatasks"
"""方針の確認をユーザーが指定しているため、判定担当を起動しない質問の投入元。  pyfltr: allow-comment"""
_REVIEW_NEXT_ACTION = (
    f"agents_serverの`start`で`{_REVIEW_ROLE}.subagent.md`を起動し、返った`session_id`を"
    'この質問のfrontmatterへ`question_review: {"session": "<session_id>"}`と書く。'
    "判定と理由は`atk`がその担当の記録から取り込む。"
    '担当を起動できない時だけ`{"status": "unavailable", "reason": "<起動できない理由>"}`と書く。'
    "手順は`agent-toolkit:draft-wi/references/draft-uwi.md`「自律モードの質問を保存する前に」にある"
)
_VERDICT = re.compile(r"^(?:結果: )?判定: (ask_user|agent_decides|rewrite)[ \t]*\n+理由: (.+)", re.MULTILINE | re.DOTALL)


def _autonomous(source: str | None, scope: str | None, metadata: Mapping[str, object]) -> bool:
    if _autonomous_origin(source, scope, metadata):
        return True
    if os.environ.get(run_skill_state.RUN_ID_ENV):
        return True
    sessions = (
        delegated_session.current_conversation_session_id(os.environ),
        delegated_session.owner_session_id(os.environ),
    )
    if orchestrator_identity.in_process_loop(sessions):
        return True
    return any(session and session_state.read_state(session).get(session_state.PROCESS_WI_STATE_KEY) for session in sessions)


def _autonomous_origin(source: str | None, scope: str | None, metadata: Mapping[str, object]) -> bool:
    if source in _AUTONOMOUS_SOURCES or metadata.get("source") in _AUTONOMOUS_SOURCES:
        return True
    for value in (scope, metadata.get("scope")):
        if isinstance(value, str) and value.split() and value.split()[0] in _AUTONOMOUS_SCOPES:
            return True
    return False


def _is_review_launch(text: str) -> bool:
    document = task_documents.launched_task_document(message_format.delegation_delivery_body(text) or text)
    return document is not None and document.name == _REVIEW_ROLE + task_documents.TASK_DOCUMENT_SUFFIX


def _conversations(session_id: str) -> tuple[str, frozenset[str]]:
    """会話のIDか担当のIDから、今の会話と、担当が交代する前の会話のIDを返す。  pyfltr: allow-comment"""
    if not agents_db.is_agent_id(session_id):
        return session_id, frozenset()
    current = (agents_db.read(session_id) or {}).get("conversation_id") or session_id
    return current, agents_db.with_conversations([session_id]) - {session_id, current}


def _recorded_events(conversation_id: str) -> list[session_record_format.SessionEvent]:
    record = session_record_paths.find_session_record(conversation_id)
    events: list[session_record_format.SessionEvent] = []
    if record is not None:
        for path in record.paths:
            entries, _ = session_record_format.parse_records(path.read_text(encoding="utf-8", errors="replace"))
            events += session_record_format.record_events(record.engine, entries)
    return events


def _recorded_verdict(session_id: str) -> tuple[str, str]:
    """判定担当のセッションの記録から、最後の判定と理由を読む。  pyfltr: allow-comment

    判定は`atk agents wait`で受け取ると結果ファイルから消えるため、残るセッションの記録を使う。
    """
    current, previous = _conversations(session_id)
    events = _recorded_events(current)
    launches = [event for conversation in previous for event in _recorded_events(conversation)] + events
    if not any(event.kind in ("user", "developer", "injected") and _is_review_launch(event.text or "") for event in launches):
        raise WebInputError(
            Check.MISTAKE.explain(f"question_reviewのsessionは、{_REVIEW_ROLE}の担当の記録ではありません: {session_id}"),
            next_action=_REVIEW_NEXT_ACTION,
        )
    replies = [event.text for event in events if event.kind == "assistant" and event.text]
    verdict = _VERDICT.search(replies[-1]) if replies else None
    if verdict is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"{_REVIEW_ROLE}の担当の最後の応答に、判定と理由がありません: {session_id}"),
            next_action=(
                "担当の終了を`atk agents wait`で待ってから投入し直す。終了済みなら、`send_message`で判定の形式での返却を頼む"
            ),
        )
    return verdict[1], verdict[2].strip()


def _reviewed(record: object, *, policy_confirmation: bool) -> dict[str, str]:
    """保存する判定を返す。質問を起草した担当が自分で書いた`ask_user`は受け付けない。  pyfltr: allow-comment"""
    if isinstance(record, dict) and set(record) == {"status", "reason"}:
        status, reason = record["status"], record["reason"]
        accepted = ("ask_user", "unavailable") if policy_confirmation else ("unavailable",)
        if status in accepted and isinstance(reason, str) and reason.strip():
            return {"status": status, "reason": reason}
    if not (isinstance(record, dict) and set(record) == {"session"} and isinstance(record["session"], str)):
        raise WebInputError(
            Check.MISTAKE.explain(f"自律モードの質問に、{_REVIEW_ROLE}の担当の判定（question_review）がありません"),
            next_action=_REVIEW_NEXT_ACTION,
        )
    session_id = record["session"]
    status, reason = _recorded_verdict(session_id)
    if status == "agent_decides":
        raise WebInputError(
            Check.MISTAKE.explain(
                f"{_REVIEW_ROLE}の担当は、エージェントが決める事項と判定しました（question_review）: {reason}"
            ),
            next_action="質問を保存せず、理由に沿って自分で決めて作業を続ける",
        )
    if status == "rewrite":
        raise WebInputError(
            Check.MISTAKE.explain(
                f"{_REVIEW_ROLE}の担当は、質問の画面だけでは判断できないと判定しました（question_review）: {reason}"
            ),
            next_action="質問の文面を直し、同じ担当へ`send_message`で直した原稿の判定を頼んでから投入し直す",
        )
    return {"status": status, "reason": reason, "session": session_id}


def review_question(
    metadata: Mapping[str, object],
    *,
    entry_type: str,
    question_type: str | None,
    source: str | None,
    scope: str | None,
    asking_again: bool = False,
) -> dict[str, str] | None:
    """自律モードの質問に事前判定があることを確かめ、保存する記録を返す。対象外なら`None`を返す。

    `asking_again`は聞き直し。UWIの投入元は聞き直す会話の種類を表さないため、会話だけで自律モードを決める。
    pyfltr: allow-comment
    """
    if (
        entry_type != WI_TYPE_UWI
        or not is_agent_environment()
        or question_type in (QUESTION_TYPE_REPORT, QUESTION_TYPE_POST_APPROVAL)
        or not _autonomous(source, scope, {} if asking_again else metadata)
    ):
        return None
    policy_confirmation = _POLICY_CONFIRMATION_SOURCE in (source, metadata.get("source"))
    return _reviewed(metadata.get(REVIEW_KEY), policy_confirmation=policy_confirmation)
