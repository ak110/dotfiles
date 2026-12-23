"""エンジン自身の会話の記録に、送った依頼が入ったかを照合する処理。  pyfltr: allow-comment

依頼を送った後に担当のプロセスが止まった時、送り直してよいかはこの照合だけで決める。
実行中のturnへ足した追送が、turnの終わりまでに読まれたかも、ここで決める。
"""

from __future__ import annotations

from agent_toolkit._common import message_format, opencode_records, runtime_environment, session_record_paths

_USER_LINES = {
    "claude": ('"type":"user"', '"type":"queued_command"'),
    "codex": ('"role":"user"',),
    "agy": ('"type":"USER_INPUT"',),
}
"""ユーザーの入力を書いた行だけが持つ、空白を除いた文字列。応答の中の引用を入力と取り違えない。  pyfltr: allow-comment

Claudeは、実行中のturnが読んだ追送を`queued_command`の添付として書く。読む前の追送（`queue-operation`）は数えない。
根拠は`docs/development/audit-records-agents-server.md`の次の節にある。
「agent-toolkit/agent_toolkit/_agents_server/conversation_inputs.py：実行中のturnが読んだ追送の記録：2026年12月24日」
"""


def recorded(engine: str, conversation_id: str, message_id: int) -> bool | None:
    """依頼が会話の記録にあるかを返す。記録がないか読めない時はNoneを返す。  pyfltr: allow-comment"""
    return _find(engine, conversation_id, message_id, answered=False)


def read(engine: str, conversation_id: str, message_id: int) -> bool | None:
    """終わったturnが依頼を読んだかを返す。記録がないか読めない時はNoneを返す。  pyfltr: allow-comment

    Claudeは、turnの終わりに残った追送で次のturnを始めるので、入力の後にモデルの応答がある時だけ読んだとする。
    ほかのエンジンは、実行中のturnへ足した入力を同じturnで処理する。
    """
    return _find(engine, conversation_id, message_id, answered=engine == "claude")


def _find(engine: str, conversation_id: str, message_id: int, *, answered: bool) -> bool | None:
    # JSONでは`<`と`>`が別の書き方になることがあるため、印の中の文字だけを探す。  pyfltr: allow-comment
    needle = message_format.request_marker(message_id).strip("<!->").lstrip()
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
        found = any(needle in line and any(mark in line.replace(" ", "") for mark in _USER_LINES[engine]) for line in stream)
        return found and (not answered or any('"type":"assistant"' in line.replace(" ", "") for line in stream))
