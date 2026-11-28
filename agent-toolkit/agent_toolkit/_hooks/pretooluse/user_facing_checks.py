from __future__ import annotations

import hashlib
import json
import re

from agent_toolkit._common import response_language_check as _response_language_check
from agent_toolkit._common.session_state import update_state
from agent_toolkit._hooks import agent_id as _agent_id
from agent_toolkit._hooks.notice import block_formatter, consume_resend
from agent_toolkit._hooks.pretooluse.content_checks import _warn_mojibake
from agent_toolkit._hooks.pretooluse.decision import Decision
from agent_toolkit._hooks.pretooluse.notices import _block_notice
from agent_toolkit._hooks.pretooluse.warning_context import format_warning_context
lazy from agent_toolkit._hooks.norm_excuse_gate import warning_for_texts

USER_FACING_TEXT_TOOL_NAMES: frozenset[str] = frozenset({"AskUserQuestion", "ExitPlanMode"})
_recommendation_review_block = block_formatter("recommendation_review")


def recommendation_review(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> str | None:
    if not session_id or not _agent_id.is_main_agent_context(payload):
        return None
    if not any(
        ".options[" in field and ("推奨" in value or re.search(r"\brecommended\b", value, re.IGNORECASE))
        for field, value in _user_facing_text_fields(tool_name, tool_input)
    ):
        return None
    if consume_resend(
        session_id,
        _agent_id.MAIN_AGENT_ID,
        "recommendation_review_by_actor",
        json.dumps(tool_input, sort_keys=True, ensure_ascii=False),
    ):
        return None
    return _recommendation_review_block(
        "推奨付きの質問はまだ送っていない。",
        fix=(
            "`agent-toolkit:atk-mode/playbooks/confirmation.md`「確認要否の判定」に従ってください。"
            "技術で決まることは質問せず、推奨案を方針へ書いて進めてください。"
            "本人の目的・選好・未開示の制約・認可を確かめる必要があれば、同じ内容を送り直してください。"
        ),
    )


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


def language_retry(payload: dict, tool_name: str, tool_input: dict, *, remember: bool) -> bool:
    session_id = payload.get("session_id", "")
    if not isinstance(session_id, str) or not session_id:
        return False
    actor = _agent_id.resolve_hook_agent_id(payload)
    fingerprint = hashlib.sha256(json.dumps([tool_name, tool_input], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    repeated = False

    def update(state: dict) -> dict:
        nonlocal repeated
        prior = state.get("response_language_retry_by_actor", {})
        prior = dict(prior) if isinstance(prior, dict) else {}
        repeated = prior.get(actor) == fingerprint
        if remember:
            prior[actor] = fingerprint
        else:
            prior.pop(actor, None)
        state["response_language_retry_by_actor"] = prior
        return state

    return update_state(session_id, update) and repeated


def decide_user_facing_text_tool(_payload: dict, tool_name: str, tool_input: dict) -> Decision:
    # 記述言語だけは表示前に遮断する。「遮断と警告の選択」が定める例外で、文字化けは警告に留める。  # pyfltr: allow-comment
    fields = _user_facing_text_fields(tool_name, tool_input)
    recoverable = all(_response_language_check.explanation_is_japanese(text) for _, text in fields)
    repeated = language_retry(_payload, tool_name, tool_input, remember=recoverable)
    for name, text in fields:
        # `host-claude-code.md`「ユーザー確認（AskUserQuestion）」が求める選択肢の固定表記。  # pyfltr: allow-comment
        # 本文・説明の英語判定と文字化け判定には、この除外を適用しない。  # pyfltr: allow-comment
        if tool_name == "AskUserQuestion" and name.endswith(".label"):
            text = text.removesuffix("(Recommended)").rstrip()
        outcome, _ = _response_language_check.check_text(text)
        if outcome is _response_language_check.CheckOutcome.WARN:
            if recoverable and repeated:
                continue
            return Decision(
                block=_block_notice(
                    f"対象の入力欄: `{name}`。この入力本文を日本語の説明として判定できないため、呼び出しを止めた。",
                    fix=(
                        _response_language_check.WARNING_FIX
                        + "引用・入力素材だけが英語で、説明が日本語なら、同じ主体から同じツールへ同一入力を再発行してください。"
                    ),
                )
            )
    warnings = [warning for warning in (_warn_mojibake(tool_name, fields),) if warning is not None]
    if fields:
        session_id = _payload.get("session_id")
        if warning := warning_for_texts(
            (text for _, text in fields),
            session_id if isinstance(session_id, str) else "",
            event_id=_payload.get("tool_use_id"),
        ):
            warnings.append(warning)
    return Decision(context=format_warning_context(warnings) if warnings else None)
