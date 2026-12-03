"""SubagentStop hook: 委譲元への空の完了報告を警告する。  pyfltr: allow-comment

委譲先での実行可否: 委譲先の空の返却を警告する。終了は止めない。
"""

from __future__ import annotations

import json

# pylint: disable-next=wrong-import-position,import-error
from agent_toolkit._hooks.notice import begin_delivery, emit_response, formatter  # noqa: E402
lazy from agent_toolkit._hooks.notice_text import SUBAGENT_EMPTY_RESULT

_HOOK_ID = "subagent-stop"


def _is_empty_completion_report(text: object) -> bool:
    return isinstance(text, str) and not text.strip()


_notice = formatter(_HOOK_ID)


def main(payload_text: str) -> int:
    try:
        payload = json.loads(payload_text or "{}")
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0

    if payload.get("stop_hook_active") is True:
        return 0

    begin_delivery()
    if _is_empty_completion_report(payload.get("last_assistant_message")):
        reason = _notice(
            SUBAGENT_EMPTY_RESULT,
            tag="warn",
            removable_cause=True,
        )
        emit_response({"systemMessage": reason})
        return 0

    return 0
