"""作業を終えるClaude CodeとCodexの本文を共通の言語判定へ渡す。  pyfltr: allow-comment

Claude Codeでは既存の非同期待機が残るStopを除き、途中待機の書き直しを求めない。

委譲先での実行可否: 内部返却の言語判定は行わない。

"""

import json

from agent_toolkit._common import response_language_check
from agent_toolkit._common.response_language_check import CheckOutcome, check_text
from agent_toolkit._hooks.agent_id import is_main_agent_context
from agent_toolkit._hooks.notice import formatter
lazy from agent_toolkit._common.session_state import read_state
lazy from agent_toolkit._hooks.background_tasks import is_pending_async_work
lazy from agent_toolkit._hooks.delivered_repost_gate import current_turn_delivery
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice_render import language_completion
lazy from agent_toolkit._hooks.notice_text import LANGUAGE_FINAL_REPLY

_notice = formatter("response-language")


def evaluate(payload_text: str) -> tuple[str, str]:
    try:
        payload = json.loads(payload_text)
    except ValueError, TypeError:
        return "", ""
    if not isinstance(payload, dict) or payload.get("stop_hook_active") is True:
        return "", ""
    if not is_main_agent_context(payload):
        return "", ""
    text = payload.get("last_assistant_message")
    if not isinstance(text, str):
        return "", ""
    outcome, _ = check_text(text)
    if outcome is not CheckOutcome.WARN:
        return "", ""
    if not is_codex_payload(payload) and not is_antigravity_payload(payload):
        transcript = payload.get("transcript_path")
        session = payload.get("session_id")
        session_id = session if isinstance(session, str) else ""
        if is_pending_async_work(
            transcript if isinstance(transcript, str) else "",
            session_id,
            background_tasks=payload.get("background_tasks"),
            session_state=read_state(session_id) if session_id else None,
        ):
            return "", ""
        if isinstance(transcript, str) and transcript and current_turn_delivery(transcript)[1] is False:
            return "notify_user", _notice(
                LANGUAGE_FINAL_REPLY,
                tag="warn",
                removable_cause=True,
            )
    return "notify_user", _notice(
        language_completion(plain_text=response_language_check._plain_text(text)),  # pylint: disable=protected-access
        tag="warn",
        removable_cause=True,
    )
