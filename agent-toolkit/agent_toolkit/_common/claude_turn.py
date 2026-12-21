import json
import re

from agent_toolkit._common import transcript
from agent_toolkit._common.message_format import starts_with_auto_element

# pyfltr: allow-comment -- 組み込みコマンドにはoriginがない。内容の判定には包装を外した引数を渡す。
_COMMAND_INPUT = re.compile(
    r"\s*<command-name>/[^<\s]+</command-name>\s*"
    r"<command-message>[^<]*</command-message>\s*<command-args>([\s\S]*)</command-args>\s*"
)


def latest_human_turn_context(lines: list[str]) -> tuple[str, list[dict], str | None] | None:
    prompt: str | None = None
    entries: list[dict] = []
    human_id: str | None = None
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        raw_text = input_text(entry)
        text = human_prompt(entry, raw_text) if raw_text is not None else None
        if text is not None:
            prompt, entries = text, []
            value = entry.get("uuid")
            human_id = value if isinstance(value, str) and value else None
        elif prompt is not None:
            entries.append(entry)
    return None if prompt is None else (prompt, entries, human_id)


def human_prompt_text(entry: dict) -> str | None:
    if not isinstance(entry, dict) or entry.get("isSidechain"):
        return None
    raw_text = input_text(entry)
    return human_prompt(entry, raw_text) if raw_text is not None else None


def input_text(entry: dict) -> str | None:
    if entry.get("type") == "user":
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return content if isinstance(content, str) else None
    if entry.get("type") == "attachment":
        attachment = entry.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            return transcript.queued_prompt_text(attachment.get("prompt"))
    return None


def _is_human_input(entry: dict) -> bool:
    """ホストの`origin.kind=human`で人の入力を決める。

    要素の種別と既知の機械文言の除外だけでは、圧縮・peer・自動継続・SDKなど未知の機械入力まで応答の対象になるためである。

    pyfltr: allow-comment
    """
    source = entry.get("attachment") if entry.get("type") == "attachment" else entry
    origin = source.get("origin") if isinstance(source, dict) else None
    return isinstance(origin, dict) and origin.get("kind") == "human"


def human_prompt(entry: dict, text: str) -> str | None:
    if entry.get("isMeta") or starts_with_auto_element(text):
        return None
    human = _is_human_input(entry)
    if entry.get("type") == "user" and (human or "origin" not in entry):
        command = _COMMAND_INPUT.fullmatch(text)
        if command is not None:
            # pyfltr: allow-comment -- 引数の無い組み込みコマンドには返す内容が無い（圧縮の予約が送る`/compact`など）。
            return command[1].strip() or None
    return text if human else None
