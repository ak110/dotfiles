import re

from agent_toolkit._common import transcript
from agent_toolkit._common.message_format import starts_with_auto_element
from agent_toolkit._common.record_rows import is_sidechain

_COMMAND_INPUT = re.compile(
    r"\s*<command-name>/[^<\s]+</command-name>\s*"
    r"<command-message>[^<]*</command-message>\s*<command-args>([\s\S]*)</command-args>\s*"
)


def human_prompt_text(entry: dict) -> str | None:
    if not isinstance(entry, dict) or is_sidechain(entry):
        return None
    raw_text = input_text(entry)
    return human_prompt(entry, raw_text) if raw_text is not None else None


def input_text(entry: dict) -> str | None:
    """画像だけの人の発話は、発話がないことを表すNoneと分けて空文字列を返す。 pyfltr: allow-comment(判断の理由)"""
    if entry.get("type") == "user":
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and _is_human_input(entry):
            return transcript.queued_prompt_text(content) or ""
        return content if isinstance(content, str) else None
    if entry.get("type") == "attachment":
        attachment = entry.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            return transcript.queued_prompt_text(attachment.get("prompt")) or ("" if _is_human_input(entry) else None)
    return None


def _is_human_input(entry: dict) -> bool:
    """ホストの`origin.kind=human`で人の入力を決める。

    要素の種別と既知の機械文言の除外だけでは、圧縮・peer・自動継続・SDKなど未知の機械入力まで応答の対象になるためである。
    pyfltr: allow-comment(判断の理由)
    """
    source = entry.get("attachment") if entry.get("type") == "attachment" else entry
    origin = source.get("origin") if isinstance(source, dict) else None
    return isinstance(origin, dict) and origin.get("kind") == "human"


def is_human_turn(entry: dict) -> bool:
    """`/compact`などの組み込みのコマンドは`origin`がなく、含まない。 pyfltr: allow-comment(外部制約)"""
    if is_sidechain(entry) or entry.get("isMeta") or not _is_human_input(entry):
        return False
    return (text := input_text(entry)) is not None and not starts_with_auto_element(text)


def human_prompt(entry: dict, text: str) -> str | None:
    if entry.get("isMeta") or starts_with_auto_element(text):
        return None
    human = _is_human_input(entry)
    if entry.get("type") == "user" and (human or "origin" not in entry):
        command = _COMMAND_INPUT.fullmatch(text)
        if command is not None:
            return command[1].strip() or None
    return text if human else None
