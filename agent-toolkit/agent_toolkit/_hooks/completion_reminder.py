"""対話の`atk-mode`が、完了報告も質問もせずにターンを終えようとしたら、同じ発話で1回だけ続行させる。

委譲先での実行可否: ユーザーへ報告するメインだけを対象とし、サブエージェント・委譲先・Antigravityは判定しない。
撤去した前のバージョン（`aeee8cfc99`）と違い、報告の有無だけを見て、本文の書式や言い回しは見ない。
pyfltr: allow-comment(実行時に参照)
"""

import os
import re

from agent_toolkit._hooks.notice import block_formatter
from agent_toolkit._hooks.stop_session import parse_stop_session
lazy from agent_toolkit._common import completion_exit, session_state
lazy from agent_toolkit._common.claude_turn import is_human_turn
lazy from agent_toolkit._common.delegated_session import is_delegated
lazy from agent_toolkit._common.send_to_user import COMPLETION_ENDING
lazy from agent_toolkit._hooks import completion_waits
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice_text import COMPLETION_REPORT_MISSING
lazy from agent_toolkit._hooks.transcript_scan import read_stop_entries

_REMINDED_KEY = "completion_reminded_input"
_CODEX_QUESTION = re.compile(r"^\*\*Q[0-9]+\*\*", re.MULTILINE)


def _unreported_input(payload: dict) -> str | None:
    text = payload.get("last_assistant_message")
    text = text if isinstance(text, str) else ""
    if is_codex_payload(payload):
        turn = payload.get("turn_id")
        if COMPLETION_ENDING.removesuffix("。") in text or _CODEX_QUESTION.search(text):
            return None
        return turn if isinstance(turn, str) and turn else None
    source = payload.get("transcript_path")
    if not isinstance(source, str) or not source:
        return None
    entries = read_stop_entries(source)
    start = next((index for index in range(len(entries) - 1, -1, -1) if is_human_turn(entries[index])), None)
    if start is None:
        return None
    since = entries[start:]
    # 裏の作業の結果が届く前の報告は、その結果を含まない。 pyfltr: allow-comment(判断の理由)
    if completion_exit.has_delivered_result(entries[max(start, completion_exit.current_turn_start(entries)) :]):
        return None
    # 画面が送信を受け付けない時は、送信の失敗の案内どおり最後の本文で報告する。 pyfltr: allow-comment(判断の理由)
    if COMPLETION_ENDING.removesuffix("。") in text and any(
        block.get("is_error") is True for *_, block in completion_exit.send_attempts(since)
    ):
        return None
    identifier = entries[start].get("uuid")
    return identifier if isinstance(identifier, str) and identifier else None


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    if (
        is_antigravity_payload(payload)
        or not is_main_agent_context(payload)
        or is_delegated(os.environ)
        or os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "sdk-cli"
    ):
        return "approve", ""
    state = session_state.read_state(session_id)
    if state.get(session_state.COMPLETION_DIALOGUE_KEY) is not True:
        return "approve", ""
    identifier = _unreported_input(payload)
    if identifier is None or state.get(_REMINDED_KEY) == identifier:
        return "approve", ""
    if payload.get("session_crons") or completion_waits.waiting(payload, session_id, state):
        return "approve", ""
    if not session_state.update_state(session_id, lambda old: {**old, _REMINDED_KEY: identifier}):
        return "approve", ""
    return "block", block_formatter("completion_reminder")(COMPLETION_REPORT_MISSING)
