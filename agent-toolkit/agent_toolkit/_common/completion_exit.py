from __future__ import annotations

import json
import os
import pathlib
import re
from collections.abc import Iterator, Mapping
from typing import Literal

from agent_toolkit._common import host_homes, session_record_paths, transcript
from agent_toolkit._common.agents_server_tools import is_send_to_user_tool
from agent_toolkit._common.send_to_user import COMPLETION_KIND, normalize_completion_message

LAUNCH_ENV = "AGENT_TOOLKIT_COMPLETION_LAUNCH_ID"
DISABLE_ENV = "AGENT_TOOLKIT_KEEP_SESSION"
_COMPACTION_TOOL = "mcp__plugin_agent-toolkit_agents_server__compact_conversation"
# REPLの中の呼び出しは`tools["<名前>"](...)`の形だけを予約とみなし、名前を含む検索や読み取りを除く。 pyfltr: allow-comment
_REPL_COMPACTION_CALL = re.compile(re.escape(_COMPACTION_TOOL) + r"""\\?["']\]\s*\(""")

MissingDelivery = Literal["failed", "previous-turn", "missing-copy", "unconfirmed"]


def reserves_compaction_block(block: dict, text: str | None = None) -> bool:
    if block.get("name") == _COMPACTION_TOOL:
        return True
    if block.get("name") != "REPL":
        return False
    raw = json.dumps(block.get("input"), ensure_ascii=False) if text is None else text
    return _REPL_COMPACTION_CALL.search(raw) is not None


def turn_reserves_compaction(entries: list[dict]) -> bool:
    for entry, block in conversation_tool_blocks(entries[current_turn_start(entries) :]):
        if entry.get("type") == "assistant" and block.get("type") == "tool_use" and reserves_compaction_block(block):
            return True
    return False


def state_path(launch: str, *, root: pathlib.Path | None = None) -> pathlib.Path | None:
    if re.fullmatch(r"[0-9a-f]{32}", launch) is None:
        return None
    directory = root if root is not None else host_homes.claude_config_dir()
    return directory / "agent-toolkit-function-hooks" / f"completion-exit-{launch}.txt"


def read_state(path: pathlib.Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return {}
    return value if isinstance(value, dict) else {}


def write_state(path: pathlib.Path, state: dict) -> None:
    pending = path.with_suffix(".pending.txt")
    pending.write_text(json.dumps(state), encoding="utf-8")
    pending.replace(path)


def _receipt_path(session: str, identifier: object, root: pathlib.Path | None) -> pathlib.Path | None:
    if re.fullmatch(r"[A-Za-z0-9_-]+", session) is None:
        return None
    if not isinstance(identifier, str) or re.fullmatch(r"[a-f0-9]{32}", identifier) is None:
        return None
    directory = root if root is not None else host_homes.claude_config_dir()
    return directory / "agent-toolkit-function-hooks" / "completion-receipts" / session / f"{identifier}.json"


def save_receipt(session: str, identifier: object, body: str, *, root: pathlib.Path | None = None) -> bool:
    path = _receipt_path(session, identifier, root)
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 送達IDは再利用せず、古いコピーを後から差し替えない。 pyfltr: allow-comment
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(json.dumps(body, ensure_ascii=False).encode("utf-8"))
    except OSError, UnicodeError:
        return False
    return True


def keep_delivered_report(session: str | None, result: Mapping[str, object], body: str) -> str:
    if not session or result.get("ok") is not True or save_receipt(session, result.get("id"), body):
        return ""
    return "\n本文は表示済みだが、再表示のコピーを保存できなかった。本文は再送しない。"


def read_receipt(session: str, identifier: object, *, root: pathlib.Path | None = None) -> str | None:
    path = _receipt_path(session, identifier, root)
    if path is None:
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return None
    return body if isinstance(body, str) else None


def record_path(session: str, *, root: pathlib.Path | None = None) -> pathlib.Path | None:
    paths = session_record_paths.find_claude_records(session, claude_home=root)
    return paths[0] if len(paths) == 1 else None


def conversation_tool_blocks(entries: list[dict]) -> Iterator[tuple[dict, dict]]:
    for entry in entries:
        if entry.get("isSidechain") or entry.get("type") not in ("assistant", "user"):
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            yield from ((entry, item) for item in content if isinstance(item, dict))


def _result_objects(entry: dict, block: dict) -> Iterator[dict]:
    content = block.get("content")
    items = content if isinstance(content, list) else [{"text": content}]
    # REPL内のMCP呼び出しは同じIDの仮想tool_resultの本文が空で、応答はtoolUseResultに残る。pyfltr: allow-comment
    if entry.get("isVirtual") is True:
        items = [*items, {"text": entry.get("toolUseResult")}]
    for item in items:
        body = item.get("text") if isinstance(item, dict) else None
        if not isinstance(body, str):
            continue
        try:
            value = json.loads(body)
        except ValueError, RecursionError:
            continue
        if isinstance(value, dict):
            yield value


def ui_receipt(entry: dict, block: dict) -> dict | None:
    if block.get("is_error") is True:
        return None
    return next((value for value in _result_objects(entry, block) if value.get("ok") is True), None)


def completion_call(block: dict) -> tuple[str, str | None] | None:
    if block.get("type") != "tool_use" or not is_send_to_user_tool(block.get("name")):
        return None
    args, identifier = block.get("input"), block.get("id")
    if not isinstance(args, dict) or args.get("kind") != COMPLETION_KIND or not isinstance(identifier, str):
        return None
    message, reference = args.get("message"), args.get("body_ref")
    if isinstance(message, str) and reference is None:
        return identifier, message
    if message is None and isinstance(reference, str):
        return identifier, None
    return None


def reports(entries: list[dict], *, session: str = "", root: pathlib.Path | None = None) -> dict[str, str]:
    calls: dict[str, str | None] = {}
    delivered: dict[str, str] = {}
    for entry, block in conversation_tool_blocks(entries):
        if (call := completion_call(block)) is not None:
            calls[call[0]] = call[1]
        if (
            block.get("type") == "tool_result"
            and isinstance(identifier := block.get("tool_use_id"), str)
            and identifier in calls
            and (receipt := ui_receipt(entry, block)) is not None
        ):
            message = calls[identifier]
            if message is not None:
                delivered[identifier] = normalize_completion_message(message)
            elif (body := read_receipt(session, receipt.get("id"), root=root)) is not None:
                delivered[identifier] = body
    return delivered


def current_turn_start(entries: list[dict]) -> int:
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if entry.get("isSidechain"):
            continue
        kind = entry.get("type")
        if entry.get("isCompactSummary") or (kind == "system" and entry.get("subtype") == "compact_boundary"):
            return index + 1
        attachment = entry.get("attachment")
        if (
            kind == "attachment"
            and isinstance(attachment, dict)
            and (attachment.get("type") == "queued_command" or attachment.get("commandMode") == "task-notification")
        ):
            return index + 1
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if (
            kind == "user"
            and not entry.get("isMeta")
            and (
                isinstance(content, str)
                or isinstance(content, list)
                and any(isinstance(item, dict) and item.get("type") == "text" for item in content)
            )
        ):
            return index + 1
    return 0


def current_reports(entries: list[dict], *, session: str = "") -> dict[str, str]:
    return reports(entries[current_turn_start(entries) :], session=session)


def send_attempts(entries: list[dict]) -> Iterator[tuple[int, int, str | None, dict, dict]]:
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
    for sent, index, text, entry, block in send_attempts(entries):
        if text is not None and block.get("is_error") is not True and ui_receipt(entry, block) is not None:
            yield sent, index, text


def has_delivered_result(entries: list[dict]) -> bool:
    calls: set[str] = set()
    for entry, block in conversation_tool_blocks(entries):
        if (call := completion_call(block)) is not None:
            calls.add(call[0])
        if (
            block.get("type") == "tool_result"
            and isinstance(identifier := block.get("tool_use_id"), str)
            and identifier in calls
            and ui_receipt(entry, block) is not None
        ):
            return True
    return False


def missing_delivery(entries: list[dict]) -> MissingDelivery:
    start = current_turn_start(entries)
    calls: dict[str, str | None] = {}
    failed = False
    for entry, block in conversation_tool_blocks(entries[start:]):
        if (call := completion_call(block)) is not None:
            calls[call[0]] = call[1]
        if (
            block.get("type") != "tool_result"
            or not isinstance(identifier := block.get("tool_use_id"), str)
            or identifier not in calls
        ):
            continue
        if ui_receipt(entry, block) is not None:
            if calls[identifier] is None:
                return "missing-copy"
        elif block.get("is_error") is True or any(value.get("ok") is False for value in _result_objects(entry, block)):
            failed = True
    if failed:
        return "failed"
    if not calls and start and has_delivered_result(entries[:start]):
        return "previous-turn"
    return "unconfirmed"


def report_text(state: dict, *, root: pathlib.Path | None = None) -> str | None:
    session, call = state.get("session"), state.get("call")
    if state.get("status") != "exiting" or not isinstance(session, str) or not isinstance(call, str):
        return None
    path = record_path(session, root=root)
    return (
        reports(transcript.read_transcript_entries(str(path)), session=session, root=root).get(call)
        if path is not None
        else None
    )
