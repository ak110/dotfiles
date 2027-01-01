from __future__ import annotations

import functools

from agent_toolkit._common import message_format, opencode_records, runtime_environment, session_record_paths

_USER_LINES = {
    "claude": ('"type":"user"', '"type":"queued_command"'),
    "codex": ('"role":"user"',),
    "agy": ('"type":"USER_INPUT"',),
}
"""Claudeは、実行中のターンが読んだ追送を`queued_command`の添付として書く。
読む前の追送（`queue-operation`）は数えない。
根拠は`docs/development/audit-records-agents-server.md`の次の節にある。
「agent-toolkit/agent_toolkit/_agents_server/conversation_inputs.py：実行中のターンが読んだ追送の記録：2026年12月24日」
pyfltr: allow-comment(外部制約)
"""

_ANSWERS = {"claude": '"type":"assistant"', "agy": '"type":"PLANNER_RESPONSE"'}
_CANCELED = '"status":"CANCELED"'
"""Antigravityは、中断した応答もこの状態で記録に残す。 pyfltr: allow-comment(外部制約)"""


def recorded(engine: str, conversation_id: str, message_id: int) -> bool | None:
    return _find(engine, conversation_id, message_id, answered=False)


def read(engine: str, conversation_id: str, message_id: int) -> bool | None:
    """Claudeは、ターンの終わりに残った追送で次のターンを始め、Antigravityは、フックが渡した追送をモデルの呼び出しの前に記録する。
    そのため、入力の後にモデルの応答がある時だけ読んだとする。
    ほかのエンジンは、実行中のターンへ足した入力を同じターンで処理する。 pyfltr: allow-comment(外部制約)
    """
    return _find(engine, conversation_id, message_id, answered=engine in _ANSWERS)


def _is_answer(engine: str, line: str) -> bool:
    compact = line.replace(" ", "")
    return _ANSWERS[engine] in compact and _CANCELED not in compact


def _find(engine: str, conversation_id: str, message_id: int, *, answered: bool) -> bool | None:
    # JSONでは`<`と`>`が別の書き方になることがあるため、印の中の文字だけを探す。 pyfltr: allow-comment(外部制約)
    needle = message_format.request_marker(message_id).strip("<!->").lstrip()
    if engine == "opencode":
        return opencode_records.has_user_text(conversation_id, needle, runtime_environment.environment())
    marks = _USER_LINES.get(engine)
    if marks is None:
        return None
    if engine == "claude":
        paths = session_record_paths.find_claude_records(conversation_id)
    elif engine == "codex":
        paths = session_record_paths.find_codex_records(conversation_id)
    else:
        record = session_record_paths.antigravity_record(conversation_id)
        paths = () if record is None else (record,)
    if not paths:
        return None
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as stream:
            found = any(needle in line and any(mark in line.replace(" ", "") for mark in marks) for line in stream)
            if found and (not answered or any(map(functools.partial(_is_answer, engine), stream))):
                return True
    return False
