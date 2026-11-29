import json
import pathlib
import re

import pytest

from agent_toolkit._common import message_format
from agent_toolkit._common.session_state import read_state
from agent_toolkit._hooks import notice, output_budget, user_prompt_submit
from agent_toolkit._hooks.message_format import llm_notice
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_SESSION = "hook-budget-test"


def _read_reference(text: str) -> str:
    match = re.search(r"`([^`]+hook-context-[0-9a-f]+\.md)`", text)
    assert match is not None
    return pathlib.Path(match[1]).read_text(encoding="utf-8")


@pytest.mark.parametrize("extra_chars", [0, 1])
def test_public_entry_bounds_notification_body(extra_chars: int, monkeypatch: pytest.MonkeyPatch) -> None:
    body = "高" * (output_budget.NOTICE_BODY_CHARS + extra_chars)
    sent: list[str] = []

    def handler(_payload: str) -> int:
        sent.append(llm_notice(body, "fixture"))
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": sent[0]}}))
        return 0

    monkeypatch.setattr(user_prompt_submit, "main", handler)
    result = _run_hook_in_process("user_prompt_submit", {"hook_event_name": "UserPromptSubmit", "session_id": _SESSION})
    assert result.returncode == 0
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    if extra_chars:
        assert output_budget.OVER_LIMIT_MARKER in context
        assert _read_reference(context) == sent[0]
        assert context.startswith('<atk-auto source="fixture" kind="notice">')
        assert len(context) < output_budget.NOTICE_BODY_CHARS
    else:
        assert context == sent[0]


def test_total_limit_across_output_fields_preserves_decision_and_full_text() -> None:
    with message_format.record_generated() as generated:
        contexts = [llm_notice(char * 2100, "fixture") for char in "甲乙"]
        reason = llm_notice("丙" * 2100, "fixture", tag="block")
    joined = "\n".join(contexts)
    response = {
        "decision": "block",
        "reason": reason,
        "hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": joined},
    }
    assert len(notice.output_text(response)) > output_budget.HOOK_CONTEXT_CHARS
    assert output_budget.bound_response(response, _SESSION, generated)
    assert response["decision"] == "block"
    assert len(notice.output_text(response)) <= output_budget.HOOK_CONTEXT_CHARS
    assert _read_reference(response["reason"]) == reason
    assert _read_reference(response["hookSpecificOutput"]["additionalContext"]) == joined


def test_oversized_delayed_notifications_use_one_reference() -> None:
    messages = [f"{index}:" + "文" * 2000 for index in range(4)]
    response = {"injectSteps": [{"ephemeralMessage": item} for item in messages]}
    assert output_budget.bound_response(response, _SESSION)
    assert len(response["injectSteps"]) == 1
    text = notice.output_text(response)
    assert len(text) <= output_budget.HOOK_CONTEXT_CHARS
    assert _read_reference(text) == "\n\n".join(messages)


@pytest.mark.parametrize("can_save", [True, False])
def test_reference_counts_as_delivery_only_when_the_full_body_is_available(can_save: bool) -> None:
    notice.begin_delivery()
    with notice.notice_cycle(_SESSION, "fixture", "main"), message_format.record_generated() as generated:
        text = notice.formatter("fixture")("原" * (output_budget.NOTICE_BODY_CHARS + 1), repeat_identity="版")
    response = {"hookSpecificOutput": {"additionalContext": text}}
    assert output_budget.bound_response(response, _SESSION if can_save else "", generated)
    context = notice.output_text(response)
    assert output_budget.OVER_LIMIT_MARKER in context
    if not can_save:
        assert "会話ID" in context
    notice.record_delivery(context)
    assert bool(read_state(_SESSION).get("notice_fingerprints")) is can_save
