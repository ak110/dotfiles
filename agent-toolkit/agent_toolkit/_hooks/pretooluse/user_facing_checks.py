from __future__ import annotations

from agent_toolkit._common import response_language_check as _response_language_check
from agent_toolkit._hooks.pretooluse.content_checks import _warn_mojibake
from agent_toolkit._hooks.pretooluse.decision import Decision
from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice
from agent_toolkit._hooks.pretooluse.warning_context import format_warning_context
lazy from agent_toolkit._hooks.norm_excuse_gate import warning_for_texts
lazy from agent_toolkit._hooks.notice_render import confirmation_without_subject, user_facing_language

USER_FACING_TEXT_TOOL_NAMES: frozenset[str] = frozenset({"AskUserQuestion", "ExitPlanMode"})
_CONFIRMATION_CATEGORIES = frozenset({"目的", "要件", "選好", "認可", "ユーザー固有の値"})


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


def _has_confirmation_subject(text: str) -> bool:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("確認区分:"):
            category, _, subject = line.removeprefix("確認区分:").partition(":")
            if category.strip() in _CONFIRMATION_CATEGORIES and subject.strip():
                return True
    return False


def _confirmation_block(questions: object) -> str | None:
    if not isinstance(questions, list):
        return None
    missing = [
        index
        for index, question in enumerate(questions, 1)
        if isinstance(question, dict)
        and (not isinstance(text := question.get("question"), str) or not _has_confirmation_subject(text))
    ]
    if not missing:
        return None
    return _block_notice(confirmation_without_subject(indexes=missing))


def decide_user_facing_text_tool(payload: dict, tool_name: str, tool_input: dict) -> Decision:
    fields = _user_facing_text_fields(tool_name, tool_input)
    warnings = [warning for warning in (_warn_mojibake(tool_name, fields),) if warning is not None]
    for name, text in fields:
        # `agent-toolkit:host-claude-code/SKILL.md`「ユーザー確認（AskUserQuestion）」の固定表記。  # pyfltr: allow-comment
        # 本文・説明の英語判定と文字化け判定には、この除外を適用しない。  # pyfltr: allow-comment
        if tool_name == "AskUserQuestion" and name.endswith(".label"):
            text = text.removesuffix("(Recommended)").rstrip()
        if tool_name == "AskUserQuestion" and name.endswith(".question"):
            text = "\n".join(line for line in text.splitlines() if not _has_confirmation_subject(line))
        outcome, _ = _response_language_check.check_text(text)
        if outcome is _response_language_check.CheckOutcome.WARN:
            warnings.append(
                _llm_notice(
                    user_facing_language(field_name=name),
                    tag="warn",
                    removable_cause=True,
                )
            )
            break
    if fields:
        session_id = payload.get("session_id")
        if warning := warning_for_texts(
            (text for _, text in fields),
            session_id if isinstance(session_id, str) else "",
            event_id=payload.get("tool_use_id"),
        ):
            warnings.append(warning)
    confirmation = _confirmation_block(tool_input.get("questions")) if tool_name == "AskUserQuestion" else None
    return Decision(block=confirmation, context=format_warning_context(warnings) if warnings else None)
