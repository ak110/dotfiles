"""Claude Codeの権限拒否について、次のツール呼び出しかStopで一度だけ案内する。  pyfltr: allow-comment

委譲先での実行可否: `agents_server`の委譲先でも実行し、委譲元への報告を案内する。
組み込みのサブエージェントの通知は同じ`agent_id`のツール呼び出しで扱い、メインのStopでは消費しない。
"""

import json
import re
import time
from typing import Literal

from agent_toolkit._common import session_layout, session_state
from agent_toolkit._hooks import notice
from agent_toolkit._hooks.agent_id import is_main_agent_context
from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._common.correction_evidence import _reverse_lines
lazy from agent_toolkit._hooks import stop_session
lazy from agent_toolkit._hooks.notice_render import permission_denial

_STATE_KEY = "pending_permission_denials"
"""未案内の権限拒否。拒否した操作の入力や診断本文は残さず、操作の承認にも使わない。  pyfltr: allow-comment"""
_SOURCE = "permission_denial_notice"
_CANCELLED_REVIEW = "another call in this response was changed after auto mode reviewed it"
# 審査が成立しなかった呼び出しについて、ホストが同じ呼び出しの1回の出し直しを認める応答。  # pyfltr: allow-comment
_REISSUE_REQUEST = re.compile(
    r"This is not a judgement against (\S+)\. Repeat the identical \1 call once "
    r"|The server-side auto mode classifier gave no verdict \(error\).*You may try the action again once, as-is\.",
    re.DOTALL,
)
_warn = notice.formatter(_SOURCE)

type _Retry = Literal["cancelled", "reissue"]


def _eligible(payload: dict, session_id: str) -> bool:
    return session_layout.valid_session_id(session_id) and not is_codex_payload(payload) and not is_antigravity_payload(payload)


def record(payload: dict, session_id: str, tool_name: object) -> None:
    if not _eligible(payload, session_id) or not isinstance(tool_name, str) or not tool_name:
        return
    tool_use_id = payload.get("tool_use_id")
    use_id = tool_use_id if isinstance(tool_use_id, str) else ""
    agent_id = payload.get("agent_id")
    actor = agent_id if isinstance(agent_id, str) else ""
    entry: dict[str, object] = {
        "session_id": session_id,
        "tool": tool_name,
        "time": time.time(),
        "tool_use_id": use_id,
        "agent_id": actor,
    }
    if isinstance(reason := payload.get("reason"), str):
        entry["reason"] = reason
        if _CANCELLED_REVIEW in reason:
            entry["review_cancelled"] = True

    def append(state: dict) -> dict | None:
        existing = state.get(_STATE_KEY)
        pending = (
            [row for row in existing if isinstance(row, dict) and row.get("session_id") == session_id]
            if isinstance(existing, list)
            else []
        )
        if use_id and any(row.get("tool_use_id") == use_id for row in pending):
            return None
        return {**state, _STATE_KEY: [*pending, entry]}

    session_state.update_state(session_id, append)


def _retry_request(payload: dict, entry: dict) -> _Retry | None:
    """失敗した呼び出しの結果の本文から、ホストが求める出し直しの種類を返す。通常の拒否は`None`。  pyfltr: allow-comment"""
    path = payload.get("transcript_path")
    use_id = entry.get("tool_use_id")
    if (
        entry.get("reason") != "Classifier unavailable"
        or not isinstance(path, str)
        or not isinstance(use_id, str)
        or not use_id
    ):
        return None
    prefix = f"The server-side auto mode classifier gave no verdict for {entry.get('tool')}: {_CANCELLED_REVIEW}"
    try:
        key = use_id.encode()
        for line in _reverse_lines(path):
            if key not in line:
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(message := row.get("message"), dict):
                continue
            if not isinstance(blocks := message.get("content"), list):
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("id") == use_id:
                    return None
                if block.get("type") == "tool_result" and block.get("tool_use_id") == use_id:
                    content = block.get("content")
                    if row.get("type") != "user" or block.get("is_error") is not True or not isinstance(content, str):
                        return None
                    if content.startswith(prefix):
                        return "cancelled"
                    return "reissue" if _REISSUE_REQUEST.match(content) else None
    except OSError, ValueError, RecursionError:
        return None
    return None


def next_notice(payload: dict, session_id: str) -> str:
    if not _eligible(payload, session_id):
        return ""
    agent_id = payload.get("agent_id")
    actor = agent_id if isinstance(agent_id, str) else ""
    claimed: dict = {}

    def applies(item: object) -> bool:
        return isinstance(item, dict) and item.get("session_id") == session_id and item.get("agent_id") == actor

    def claim(state: dict) -> dict | None:
        nonlocal claimed
        pending = state.get(_STATE_KEY)
        if not isinstance(pending, list):
            return None
        for index, item in enumerate(pending):
            if applies(item):
                claimed = item
                return {**state, _STATE_KEY: pending[:index] + pending[index + 1 :]}
        return None

    pending = session_state.read_state(session_id).get(_STATE_KEY)
    if not isinstance(pending, list) or not any(map(applies, pending)) or not session_state.update_state(session_id, claim):
        return ""
    retry = "cancelled" if claimed.get("review_cancelled") is True else _retry_request(payload, claimed)
    tool = claimed.get("tool")
    denied_tool = tool if isinstance(tool, str) else ""
    return _warn(
        permission_denial(main_agent=is_main_agent_context(payload), retry=retry, tool_name=denied_tool),
        tag="warn",
        removable_cause=False,
    )


def evaluate(payload_text: str) -> tuple[Literal["approve", "notify_user"], str]:
    resolved = stop_session.parse_stop_session(payload_text, lambda: None)
    if resolved is not None:
        session_id, payload = resolved
        if guidance := next_notice(payload, session_id):
            return "notify_user", guidance
    return "approve", ""
