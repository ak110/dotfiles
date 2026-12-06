"""途中の本文の送り方を案内する。  pyfltr: allow-comment

端末modの送達の案内が記録にある会話では、ツール呼び出しより前に通常本文を置いた場合と、
通常本文だけの応答の後、ユーザーの発話が無いままツール呼び出しが続いた場合に通知する。
最後の回答は、途中の送達の有無や成否に関係なく通常本文で書ける。

委譲先での実行可否: ユーザーへ送達するメインだけを対象とし、サブエージェントと委譲先、`send_to_user`の無いCodexは判定しない。
"""

import json
from collections.abc import Iterator
lazy import hashlib
lazy import os

from agent_toolkit._common.agents_server_tools import is_send_to_user_tool
from agent_toolkit._hooks import notice
lazy from agent_toolkit._common import session_state, transcript, uwi_watch
lazy from agent_toolkit._common.completion_exit import ui_receipt
lazy from agent_toolkit._common.json_lines import split_joined_line
lazy from agent_toolkit._common.message_format import starts_with_auto_element
lazy from agent_toolkit._hooks import agent_id, tool_input
lazy from agent_toolkit._hooks.background_tasks_notifications import _delivered_user_body
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice_text import (
    REPORT_DELIVERY_CONTINUED_AFTER_TEXT,
    REPORT_DELIVERY_SHARED_WITH_TOOL,
    SCOPE_DELIVERY_UNCONFIRMED,
    SCOPE_DELIVERY_UNCONFIRMED_WITH_UWI,
)
lazy from agent_toolkit._hooks.transcript_scan import read_stop_entries
lazy from agent_toolkit._hooks.user_response_advisor import _human_prompt, _input_text

_SEND_CONTRACT = '<atk-auto source="send-to-user-contract" kind="notice">'
_delivery_notice = notice.formatter("delivered_repost_gate")


def send_required(entries: list[dict]) -> bool:
    for entry in entries:
        attachment = entry.get("attachment") if entry.get("type") == "attachment" else None
        if (
            isinstance(attachment, dict)
            and attachment.get("type") == "hook_additional_context"
            and attachment.get("hookEvent") == "UserPromptSubmit"
            and attachment.get("hookName") == "prompt.submit"
            and isinstance(content := attachment.get("content"), list)
            and any(isinstance(item, str) and item.startswith(_SEND_CONTRACT) for item in content)
        ):
            return True
    return False


def _send_attempts(entries: list[dict]) -> Iterator[tuple[int, int, str | None, dict, dict]]:
    calls: dict[str, tuple[int, str | None]] = {}
    for index, entry in enumerate(entries):
        message = entry.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        for block in blocks if isinstance(blocks, list) else ():
            if not isinstance(block, dict):
                continue
            if (
                entry.get("type") == "assistant"
                and block.get("type") == "tool_use"
                and is_send_to_user_tool(block.get("name"))
                and isinstance(identifier := block.get("id"), str)
            ):
                args = block.get("input")
                text = args.get("message") if isinstance(args, dict) else None
                calls[identifier] = index, text if isinstance(text, str) else None
            elif (
                entry.get("type") == "user"
                and block.get("type") == "tool_result"
                and isinstance(identifier := block.get("tool_use_id"), str)
                and (request := calls.pop(identifier, None)) is not None
            ):
                sent_at, sent_text = request
                yield sent_at, index, sent_text, entry, block


def delivered_messages(entries: list[dict]) -> Iterator[tuple[int, int, str]]:
    for sent, index, text, entry, block in _send_attempts(entries):
        if text is not None and block.get("is_error") is not True and ui_receipt(entry, block) is not None:
            yield sent, index, text


def _latest_delivery_error(entries: list[dict]) -> bool | None:
    sends: set[str] = set()
    latest_error: bool | None = None
    for entry in entries:
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if (
                entry.get("type") == "assistant"
                and block.get("type") == "tool_use"
                and is_send_to_user_tool(block.get("name"))
                and isinstance(identifier := block.get("id"), str)
                and identifier
            ):
                sends.add(identifier)
            elif block.get("type") == "tool_result" and str(block.get("tool_use_id", "")) in sends:
                latest_error = block.get("is_error") is True
    return latest_error


def turn_prompt(entry: dict) -> str | None:
    attachment = entry.get("attachment")
    if (
        entry.get("type") == "attachment"
        and isinstance(attachment, dict)
        and attachment.get("commandMode") == "task-notification"
    ):
        prompt = attachment.get("prompt")
        return prompt if isinstance(prompt, str) else None
    return _input_text(entry) or _delivered_user_body(entry)


def turn_boundary(entry: dict) -> bool:
    if entry.get("isCompactSummary") is True or (entry.get("type") == "system" and entry.get("subtype") == "compact_boundary"):
        return True
    return (text := turn_prompt(entry)) is not None and (
        _human_prompt(entry, text) is not None
        or starts_with_auto_element(text)
        or text.lstrip().startswith("<task-notification")
    )


def _current_turn(entries: list[dict]) -> list[dict]:
    for index in range(len(entries) - 1, -1, -1):
        if turn_boundary(entries[index]):
            return entries[index + 1 :]
    return entries


def _progress_turn(path: str, session_id: str, *, reuse_cursor: bool = True) -> list[dict]:
    try:
        stat = os.stat(path)
    except OSError, ValueError:
        return []
    identity = [path, stat.st_dev, stat.st_ino]
    cursor = session_state.read_state(session_id).get("delivery_progress_cursor") if reuse_cursor else None
    if not isinstance(cursor, dict):
        cursor = {}
    offset, boundary = cursor.get("offset"), cursor.get("boundary")
    if (
        cursor.get("identity") != identity
        or not isinstance(offset, int)
        or not isinstance(boundary, int)
        or not 0 <= boundary <= offset <= stat.st_size
    ):
        cursor, offset, boundary = {}, 0, 0
    required = cursor.get("required") is True
    anchor = max(0, offset - 128)
    start = min(boundary, anchor) if required else anchor
    data = transcript.read_transcript_bytes(path, offset=start)
    if data is None:
        return []
    if offset and hashlib.sha256(data[anchor - start : offset - start]).hexdigest() != cursor.get("anchor"):
        data = transcript.read_transcript_bytes(path)
        if data is None:
            return []
        start, offset, boundary, required, cursor = 0, 0, 0, False, {}

    turn: list[dict] = []
    position = max(boundary, start) if required else offset
    complete = offset
    for raw in data[position - start :].split(b"\n"):
        if not raw and position == start + len(data):
            break
        position += len(raw) + 1
        finished = position <= start + len(data)
        if finished:
            complete = max(complete, position)
        try:
            entry = json.loads(raw.decode("utf-8"))
        except ValueError, RecursionError:
            joined = split_joined_line(raw)
            entry = joined[1] if joined is not None else None
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        if not required and send_required([entry]):
            if not finished:
                return _current_turn(_conversation_entries(transcript.read_transcript_lines(path) or []))
            required = True
            if offset > boundary:
                return _progress_turn(path, session_id, reuse_cursor=False)
        if turn_boundary(entry):
            if finished:
                boundary = position
            turn.clear()
        else:
            turn.append(entry)
    state = {
        "identity": identity,
        "offset": complete,
        "boundary": boundary,
        "required": required,
        "anchor": hashlib.sha256(data[max(0, complete - start - 128) : complete - start]).hexdigest(),
    }
    if state != cursor:
        session_state.update_state(session_id, lambda old: {**old, "delivery_progress_cursor": state})
    return turn if required else []


def _conversation_entries(lines: list[str]) -> list[dict]:
    entries: list[dict] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and not entry.get("isSidechain"):
            entries.append(entry)
    return entries


def current_turn_delivery(entries_path: str) -> tuple[list[dict], bool | None]:
    entries = [entry for entry in read_stop_entries(entries_path) if not entry.get("isSidechain")]
    return entries, _latest_delivery_error(_current_turn(entries))


def _visible_response_id(entries: list[dict], tool_use_id: str) -> str | None:
    visible: set[str] = set()
    response_id = None
    for entry in reversed(entries):
        if entry.get("isApiErrorMessage"):
            break
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        identifier = message.get("id")
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id") == tool_use_id:
                if not isinstance(identifier, str) or not identifier:
                    return None
                response_id = identifier
            if (
                isinstance(identifier, str)
                and block.get("type") == "text"
                and isinstance(body := block.get("text"), str)
                and body.strip()
            ):
                visible.add(identifier)
    return response_id if response_id in visible else None


def _follows_text_only_response(entries: list[dict], tool_use_id: str) -> bool:
    responses: list[tuple[str, bool, bool]] = []
    for entry in entries:
        message = entry.get("message")
        if entry.get("type") != "assistant" or entry.get("isApiErrorMessage") or not isinstance(message, dict):
            continue
        content = message.get("content")
        identifier = message.get("id")
        if not isinstance(content, list) or not isinstance(identifier, str) or not identifier:
            continue
        if not responses or responses[-1][0] != identifier:
            responses.append((identifier, False, False))
        _, visible, calls = responses[-1]
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                if block.get("id") == tool_use_id:
                    previous = responses[-2] if len(responses) > 1 else None
                    return previous is not None and previous[1] and not previous[2] and not visible and not calls
                calls = True
            elif block.get("type") == "text" and isinstance(body := block.get("text"), str) and body.strip():
                visible = True
        responses[-1] = (identifier, visible, calls)
    return False


def _unconfirmed_scope_attempt(entries: list[dict]) -> str | None:
    failed: set[str] = set()
    first_failure = None
    for _, _, body, entry, block in _send_attempts(entries):
        if body is None:
            continue
        heading = body.lstrip().partition("\n")[0].strip("# *")
        if heading == "発話の理解" or heading.startswith(("発話の理解:", "発話の理解：")):
            if block.get("is_error") is True:
                failed.add(body)
                if first_failure is None:
                    first_failure = block["tool_use_id"]
            elif ui_receipt(entry, block) is not None:
                failed.discard(body)
    return first_failure if failed else None


def pretooluse_notice(payload: dict, session_id: str) -> str | None:
    path = payload.get("transcript_path")
    tool_use_id = payload.get("tool_use_id")
    if (
        not session_id
        or not isinstance(path, str)
        or not path
        or not isinstance(tool_use_id, str)
        or not tool_use_id
        or tool_use_id.startswith("repl_")
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not agent_id.is_main_agent_context(payload)
    ):
        return None
    turn = _progress_turn(path, session_id)
    if payload.get("tool_name") in tool_input.CLAUDE_EDIT_TOOLS and (attempt := _unconfirmed_scope_attempt(turn)) is not None:
        pending_uwi = uwi_watch.awaiting(session_state.read_state(session_id))
        item = SCOPE_DELIVERY_UNCONFIRMED_WITH_UWI if pending_uwi else SCOPE_DELIVERY_UNCONFIRMED
        item = item._replace(body=f"{item.body} 対象の送信: {attempt!r}。")
        return _delivery_notice(item, subject="unconfirmed-scope-before-edit", repeat_identity=attempt) or None
    if _latest_delivery_error(turn) is True:
        return None
    if _visible_response_id(turn, tool_use_id) is None:
        if not _follows_text_only_response(turn, tool_use_id):
            return None
        return _delivery_notice(REPORT_DELIVERY_CONTINUED_AFTER_TEXT, subject="after-text-only-response") or None
    return _delivery_notice(REPORT_DELIVERY_SHARED_WITH_TOOL) or None
