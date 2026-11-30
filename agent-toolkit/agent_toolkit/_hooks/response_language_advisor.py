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
                "最後の本文を日本語の説明として判定できない。",
                tag="warn",
                removable_cause=True,
                fix="次の回答は通常のテキストで日本語で書いてください。"
                "途中で送った内容は翻訳や要約で繰り返さず、引用・入力素材はそのまま残してください。",
            )
    return "notify_user", _notice(
        "今回の完了本文を日本語の説明として判定できない。"
        + f"判定対象の冒頭: {response_language_check._plain_text(text)[:80]}\n",  # pylint: disable=protected-access
        tag="warn",
        removable_cause=True,
        fix=(
            "検出された箇所が自身の説明なら、成果・判断・未達と指定の返却形式、引用・入力素材を保って次の説明は日本語で書いてください。"
            "日本語以外が引用・入力素材・技術的な識別子だけなら、完了本文の書き直しや再出力は不要です。"
        ),
    )
