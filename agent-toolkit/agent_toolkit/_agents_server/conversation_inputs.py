"""エンジン自身の会話の記録に、送った依頼が入ったかを照合する処理。  pyfltr: allow-comment

依頼を送った後に担当のプロセスが止まった時、送り直してよいかはこの照合だけで決める。
"""

from __future__ import annotations

from agent_toolkit._common import opencode_records, runtime_environment, session_record_paths

_USER_LINES = {"claude": '"type":"user"', "codex": '"role":"user"', "agy": '"type":"USER_INPUT"'}
"""ユーザーの入力を書いた行だけが持つ、空白を除いた文字列。応答の中の引用を入力と取り違えない。  pyfltr: allow-comment"""


def marker(message_id: int) -> str:
    """依頼が会話の記録に入ったかを、後から見分ける印。JSONの中でも同じ文字列のまま残る。  pyfltr: allow-comment"""
    return f"<!-- atk m{message_id} -->"


def recorded(engine: str, conversation_id: str, message_id: int) -> bool | None:
    """依頼が会話の記録にあるかを返す。記録がないか読めない時はNoneを返す。  pyfltr: allow-comment"""
    needle = f"atk m{message_id} "
    if engine == "opencode":
        return opencode_records.has_user_text(conversation_id, needle, runtime_environment.environment())
    if engine == "claude":
        paths = session_record_paths.find_claude_records(conversation_id)
    elif engine == "codex":
        paths = session_record_paths.find_codex_records(conversation_id)
    else:
        record = session_record_paths.antigravity_record(conversation_id)
        paths = () if record is None else (record,)
    if not paths:
        return None
    with paths[0].open(encoding="utf-8") as stream:
        return any(needle in line and _USER_LINES[engine] in line.replace(" ", "") for line in stream)
