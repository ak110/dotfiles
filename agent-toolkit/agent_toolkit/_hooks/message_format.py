"""PostToolUseで`decision: "block"`を返す場合、ホストは`reason`をblock理由として直前のツール結果に添えてLLMへ渡す。
`systemMessage`はユーザー向けでLLMに届かない。 pyfltr: allow-comment(外部制約)
"""

from agent_toolkit._common.message_format import AUTO_INSERTED_ELEMENT, auto_message, xml_message

NOTICE_ELEMENT = AUTO_INSERTED_ELEMENT

__all__ = ["NOTICE_ELEMENT", "llm_notice", "xml_message"]


def llm_notice(body: str, hook_id: str, *, tag: str = "", details: str = "", structured: bool = False) -> str:
    kind = tag or "notice"
    return auto_message(body, source=hook_id, kind=kind, details=details, structured=structured)
