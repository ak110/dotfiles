from __future__ import annotations

from agent_toolkit._common import response_language_check as _response_language_check
from agent_toolkit._hooks.pretooluse.content_checks import _warn_mojibake
from agent_toolkit._hooks.pretooluse.decision import Decision
from agent_toolkit._hooks.pretooluse.notices import _llm_notice
from agent_toolkit._hooks.pretooluse.warning_context import format_warning_context
lazy from agent_toolkit._hooks.norm_excuse_gate import warning_for_texts

USER_FACING_TEXT_TOOL_NAMES: frozenset[str] = frozenset({"AskUserQuestion", "ExitPlanMode"})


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


def decide_user_facing_text_tool(payload: dict, tool_name: str, tool_input: dict) -> Decision:
    fields = _user_facing_text_fields(tool_name, tool_input)
    warnings = [warning for warning in (_warn_mojibake(tool_name, fields),) if warning is not None]
    for name, text in fields:
        # `agent-toolkit:host-claude-code/SKILL.md`「ユーザー確認（AskUserQuestion）」の固定表記。  # pyfltr: allow-comment
        # 本文・説明の英語判定と文字化け判定には、この除外を適用しない。  # pyfltr: allow-comment
        if tool_name == "AskUserQuestion" and name.endswith(".label"):
            text = text.removesuffix("(Recommended)").rstrip()
        outcome, _ = _response_language_check.check_text(text)
        if outcome is _response_language_check.CheckOutcome.WARN:
            warnings.append(
                _llm_notice(
                    f"対象の入力欄: `{name}`。この入力本文を日本語の説明として判定できない。",
                    tag="warn",
                    removable_cause=True,
                    fix=_response_language_check.WARNING_FIX,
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
    return Decision(context=format_warning_context(warnings) if warnings else None)
