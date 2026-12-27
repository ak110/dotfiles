from __future__ import annotations

import re

from agent_toolkit._common.rejection import Check
from agent_toolkit._hooks.pretooluse.content_checks import _warn_mojibake
from agent_toolkit._hooks.pretooluse.decision import Decision
from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice
from agent_toolkit._hooks.pretooluse.warning_context import format_warning_context
lazy from agent_toolkit._atk.wi import add_question_review as _add_question_review
lazy from agent_toolkit._common import response_language_check as _response_language_check
lazy from agent_toolkit._common import session_state as _session_state
lazy from agent_toolkit._hooks.notice_render import user_facing_language
lazy from agent_toolkit._hooks.notice_text import ASK_USER_REVIEW_REQUIRED

USER_FACING_TEXT_TOOL_NAMES: frozenset[str] = frozenset({"AskUserQuestion", "ExitPlanMode"})
_REVIEW_REQUIRED_TOOL_NAMES: frozenset[str] = frozenset({"AskUserQuestion"})
_UNAVAILABLE_REASON_KEY = "ask_user_review_unavailable_reason"
_USED_SESSIONS_KEY = "ask_user_reviewed_sessions"


def _check_ask_user_review(payload: dict, tool_name: str) -> str | None:
    if tool_name not in _REVIEW_REQUIRED_TOOL_NAMES:
        return None
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    state = _session_state.read_state(session_id)
    unavailable = state.get(_UNAVAILABLE_REASON_KEY)
    if isinstance(unavailable, str) and unavailable.strip():
        _session_state.update_state(
            session_id,
            lambda current: {key: value for key, value in current.items() if key != _UNAVAILABLE_REASON_KEY},
        )
        return None
    raw_used = state.get(_USED_SESSIONS_KEY)
    used = [item for item in raw_used if isinstance(item, str)] if isinstance(raw_used, list) else []
    approved = _add_question_review.find_approved_review_session(session_id, used_tokens=used)
    if approved is not None:
        approved_token, _reason = approved
        _session_state.update_state(
            session_id,
            lambda current: {
                **current,
                _USED_SESSIONS_KEY: [
                    *(item for item in current.get(_USED_SESSIONS_KEY, []) if isinstance(item, str)),
                    approved_token,
                ][-50:],
            },
        )
        return None
    return _block_notice(ASK_USER_REVIEW_REQUIRED, check=Check.MISTAKE)


def _user_facing_text_fields(tool_name: str, tool_input: dict) -> list[tuple[str, str]]:
    if tool_name == "ExitPlanMode":
        plan = tool_input.get("plan")
        return [("plan", plan)] if isinstance(plan, str) else []
    questions = tool_input.get("questions")
    if not isinstance(questions, list):
        return []
    fields: list[tuple[str, str]] = []
    for question_index, question in enumerate(questions):
        if not isinstance(question, dict):
            continue
        for name in ("question", "header"):
            value = question.get(name)
            if isinstance(value, str):
                fields.append((f"questions[{question_index}].{name}", value))
        options = question.get("options")
        if not isinstance(options, list):
            continue
        for option_index, option in enumerate(options):
            if not isinstance(option, dict):
                continue
            for name in ("label", "description"):
                value = option.get(name)
                if isinstance(value, str):
                    fields.append((f"questions[{question_index}].options[{option_index}].{name}", value))
    return fields


_SUBJECT_LINE_RE = re.compile(r"^\s*確認区分\s*[:：][^\n]*\n?")


def decide_user_facing_text_tool(payload: dict, tool_name: str, tool_input: dict) -> Decision:
    if block := _check_ask_user_review(payload, tool_name):
        return Decision(block=block)
    fields = _user_facing_text_fields(tool_name, tool_input)
    warnings = [warning for warning in (_warn_mojibake(tool_name, fields),) if warning is not None]
    for name, text in fields:
        if tool_name == "AskUserQuestion":
            if name.endswith(".label"):
                # 規範（host-claude-code「ユーザー確認（AskUserQuestion）」）が付ける固定表記なので、
                # 言語の判定から除く。 pyfltr: allow-comment(判断の理由)
                text = text.removesuffix("(Recommended)").rstrip()
            elif name.endswith(".question"):
                text = _SUBJECT_LINE_RE.sub("", text, count=1)
        outcome, _ = _response_language_check.check_text(text)
        if outcome is _response_language_check.CheckOutcome.WARN:
            warnings.append(
                _llm_notice(
                    user_facing_language(field_name=name),
                    tag="warn",
                )
            )
            break
    return Decision(context=format_warning_context(warnings) if warnings else None)
