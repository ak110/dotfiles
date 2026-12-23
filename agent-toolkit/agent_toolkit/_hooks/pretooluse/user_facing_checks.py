from __future__ import annotations

import re

from agent_toolkit._hooks.pretooluse.content_checks import _warn_mojibake
from agent_toolkit._hooks.pretooluse.decision import Decision
from agent_toolkit._hooks.pretooluse.notices import _llm_notice
from agent_toolkit._hooks.pretooluse.warning_context import format_warning_context
lazy from agent_toolkit._common import response_language_check as _response_language_check
lazy from agent_toolkit._hooks.notice_render import user_facing_language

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


_SUBJECT_LINE_RE = re.compile(r"^\s*確認区分\s*[:：][^\n]*\n?")


def decide_user_facing_text_tool(payload: dict, tool_name: str, tool_input: dict) -> Decision:
    del payload
    fields = _user_facing_text_fields(tool_name, tool_input)
    warnings = [warning for warning in (_warn_mojibake(tool_name, fields),) if warning is not None]
    for name, text in fields:
        if tool_name == "AskUserQuestion":
            if name.endswith(".label"):
                # pyfltr: allow-comment 規範（host-claude-code「ユーザー確認（AskUserQuestion）」）が付ける固定表記なので、
                # pyfltr: allow-comment 言語の判定から除く。
                text = text.removesuffix("(Recommended)").rstrip()
            elif name.endswith(".question"):
                text = _SUBJECT_LINE_RE.sub("", text, count=1)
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
    return Decision(context=format_warning_context(warnings) if warnings else None)
