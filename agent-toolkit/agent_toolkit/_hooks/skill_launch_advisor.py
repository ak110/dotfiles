"""是正の分類の後と、外部資料からAWIを起草するときの、スキルの未起動を一度だけ案内する。  pyfltr: allow-comment

判定は入力から確定できる条件（`分類:`の行、起動入力のURL、`atk wi add`の実行、スキルの起動の観測）に限る。
どの案内も遮断せず、是正の案内は直近のユーザー発話ごと、AWIの案内は作業の起動ごとに1回とする。

- 是正（Claude Codeのメインだけ）: `send_to_user`の本文か応答に`分類:`の行があり、最後の行の値が是正を含むときに、
  直近のユーザー発話の後に`agent-basics:bugfix`の起動を観測しないまま次のツールを呼ぶか、ターンを終えると案内する。
  Codexは応答本文をStopの`last_assistant_message`でしか受け取れず、Stopの非遮断の通知をモデルへ返す経路がないため対象外とする
  （`docs/development/internals-session-state-operation-skills.md`）。
- 再発防止の検収（Claude Codeのメインだけ）: 是正に分類した直近のユーザー発話の後、最終応答に`再発防止:`の行があり、
  同じ発話の後に役割`recurrence-review`の起動（agents_serverの`start`・`start_submit`か`atk agents start`）を
  セッション記録に観測できないときに、ターンの終わりで案内する。
- AWIの起草: 作業`add-awi-by-user`の起動入力にURLがあり、起動の後に`agent-toolkit:intake-request`の起動を観測しないまま
  `atk wi add`（`--dry-run`を含む）を実行するときに案内する。

委譲先での実行可否: 最上位セッションのメインだけを対象とし、サブエージェントと委譲先は判定しない。
"""

from __future__ import annotations

import json
import os
import pathlib
import re

from agent_toolkit._common.session_conversation_rows import CORRECTION_CATEGORY
lazy from agent_toolkit._common import full_reads, transcript
lazy from agent_toolkit._common.agents_server_tools import MCP_NAMESPACES
lazy from agent_toolkit._common.json_lines import split_lines
lazy from agent_toolkit._common.session_conversation_rows import interpretation_categories
lazy from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command
lazy from agent_toolkit._hooks import correction_record, notice, termination_evidence_state
lazy from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, is_main_agent_context, resolve_hook_agent_id
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice_text import (
    CORRECTION_BUGFIX_NOT_STARTED,
    INTAKE_REQUEST_NOT_STARTED,
    RECURRENCE_REVIEW_NOT_STARTED,
)
lazy from agent_toolkit._hooks.pretooluse import operation_skills
lazy from agent_toolkit._hooks.user_response_advisor import latest_human_turn_context

CORRECTION_SOURCE = "bugfix-correction"
RECURRENCE_SOURCE = "recurrence-review"
INTAKE_SOURCE = "intake-request-launch"
_STATE_KEY = "skill_launch_notices"
_WORK = "add-awi-by-user"
_URL = re.compile(r"https?://[^\s<>]+")
_TAIL_BYTES = 1024 * 1024
_SKILL_ENTRY_NAMES = frozenset({"SKILL.md", "antigravity-full-instructions.md"})
_CLASSIFICATION_BYTES = "分類".encode()
_CORRECTION_BYTES = CORRECTION_CATEGORY.encode()
_RECURRENCE_ROLE = "recurrence-review"
_RECURRENCE_LINE = re.compile(r"^\s*(?:[-*] )?再発防止[：:][ \t]*\S")
_CLI_START = re.compile(r"\bagents\s+start(?:-submit)?\b")


def _latest_human_id(path: object) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    try:
        offset = max(0, os.stat(path).st_size - _TAIL_BYTES)
        raw = transcript.read_transcript_bytes(path, offset=offset)
    except OSError:
        return None
    if raw is None:
        return None
    if offset:
        raw = raw.partition(b"\n")[2]
    raw = raw[: raw.rfind(b"\n") + 1]
    turn = latest_human_turn_context(split_lines(raw.decode("utf-8", errors="replace")))
    return turn[2] if turn is not None else None


def _may_classify_correction(path: str, last_message: object) -> bool:
    """JSONの解析の前に、セッション記録の末尾か最後の応答に分類と是正の語があるかを確かめる。  pyfltr: allow-comment"""
    texts = [last_message.encode("utf-8")] if isinstance(last_message, str) else []
    try:
        offset = max(0, os.stat(path).st_size - _TAIL_BYTES)
        raw = transcript.read_transcript_bytes(path, offset=offset)
    except OSError:
        raw = None
    texts.append(raw or b"")
    return any(_CLASSIFICATION_BYTES in text and _CORRECTION_BYTES in text for text in texts)


def _position(path: object) -> int | None:
    try:
        return os.stat(path).st_size if isinstance(path, str) and path else None
    except OSError:
        return None


def _is_skill_entry_name(path: pathlib.Path) -> bool:
    return path.name in _SKILL_ENTRY_NAMES


def _started_skills(payload: dict, tool_name: str, tool_input: dict, cwd: str) -> list[str]:
    """Codexなどスキルを入口の読取で始めるホストのため、入口の全文の読取も起動とする。  pyfltr: allow-comment"""
    if tool_name == "Skill":
        name = operation_skills.canonical_skill_name(tool_input.get("skill"))
        return [name] if name is not None else []
    if tool_name != "Read" and tool_name not in ATK_SHELL_TOOLS:
        return []
    found = []
    response = payload.get("tool_response")
    for path in full_reads.full_reads(tool_name, tool_input, response, cwd, _is_skill_entry_name):
        entry = full_reads.skill_entry(path)
        name = operation_skills.canonical_skill_name(f"{entry[0]}:{entry[1]}") if entry is not None else None
        if name is not None:
            found.append(name)
    return found


def observe(payload: dict, session_id: str, tool_name: str, tool_input: dict, cwd: str) -> None:
    names = _started_skills(payload, tool_name, tool_input, cwd)
    if not names or not session_id:
        return
    subject = resolve_hook_agent_id(payload)
    path = payload.get("transcript_path")
    # pyfltr: allow-comment -- サブエージェントの入力もメインの記録を指すため、発話との対応はメインだけで取る。
    human_id = _latest_human_id(path) if subject == MAIN_AGENT_ID and not is_codex_payload(payload) else None
    for name in names:
        operation_skills.observe_skill(session_id, subject, name, human_id=human_id, position=_position(path))


def _classified_as_correction(entries: list[dict], last_message: object) -> bool:
    if isinstance(last_message, str):
        for line in reversed(list(correction_record.unquoted_lines(last_message))):
            if categories := interpretation_categories(line):
                return CORRECTION_CATEGORY in categories
    return correction_record.classified(entries)


def _claim(session_id: str, kind: str, value: str) -> bool:
    def remember(state: dict) -> dict | None:
        records = state.get(_STATE_KEY)
        records = dict(records) if isinstance(records, dict) else {}
        if records.get(kind) == value:
            return None
        records[kind] = value
        state[_STATE_KEY] = records
        return state

    return bool(update_state(session_id, remember))


def _correction_turn(payload: dict, session_id: str, last_message: object) -> tuple[list[dict], str] | None:
    """Claude Codeのメインで、直近のユーザー発話の後の記録と発話の識別子を返す。  pyfltr: allow-comment"""
    if not session_id or not is_main_agent_context(payload) or is_codex_payload(payload) or is_antigravity_payload(payload):
        return None
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not path or not _may_classify_correction(path, last_message):
        return None
    current = correction_record.latest_turn(path)
    if current is None or not current[2]:
        return None
    return current[1], current[2]


def _correction_notice(payload: dict, session_id: str, *, last_message: object = None) -> str:
    if (turn := _correction_turn(payload, session_id, last_message)) is None:
        return ""
    entries, human_id = turn
    records = read_state(session_id).get(_STATE_KEY)
    if isinstance(records, dict) and records.get("correction") == human_id:
        return ""
    if not _classified_as_correction(entries, last_message):
        return ""
    started = operation_skills.observation(session_id, MAIN_AGENT_ID, operation_skills.BUGFIX_SKILL)
    if started is not None and started.get("human") == human_id:
        return ""
    if not _claim(session_id, "correction", human_id):
        return ""
    return notice.warning_formatter(CORRECTION_SOURCE)(
        CORRECTION_BUGFIX_NOT_STARTED,
        cause=CORRECTION_SOURCE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=human_id,
    )


def correction_notice(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> str:
    # pyfltr: allow-comment -- 起動そのものと、内側の呼び出しを個別に判定するREPLの外側の呼び出しは対象外とする。
    if tool_name == "REPL" or (
        tool_name == "Skill" and operation_skills.canonical_skill_name(tool_input.get("skill")) == operation_skills.BUGFIX_SKILL
    ):
        return ""
    return _correction_notice(payload, session_id)


def _starts_recurrence_review(name: object, args: object) -> bool:
    if not isinstance(name, str) or not isinstance(args, dict):
        return False
    if name in ATK_SHELL_TOOLS:
        command = args.get("command")
        return isinstance(command, str) and _RECURRENCE_ROLE in command and _CLI_START.search(command) is not None
    if not any(name in (namespace + "start", namespace + "start_submit") for namespace in MCP_NAMESPACES):
        return False
    arguments = args.get("arguments") if name.endswith("__start_submit") else args
    role = arguments.get("subagent_md_path") if isinstance(arguments, dict) else None
    return isinstance(role, str) and _RECURRENCE_ROLE in role


def _recurrence_notice(payload: dict, session_id: str, last_message: object) -> str:
    """是正への`再発防止:`を、独立した検収の担当を起動せずに報告するときに一度だけ案内する。  pyfltr: allow-comment"""
    if not isinstance(last_message, str) or not any(
        _RECURRENCE_LINE.match(line) for line in correction_record.unquoted_lines(last_message)
    ):
        return ""
    if (turn := _correction_turn(payload, session_id, last_message)) is None:
        return ""
    entries, human_id = turn
    if not _classified_as_correction(entries, last_message):
        return ""
    for entry in entries:
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else ():
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and _starts_recurrence_review(block.get("name"), block.get("input"))
            ):
                return ""
    if not _claim(session_id, "recurrence", human_id):
        return ""
    return notice.warning_formatter(RECURRENCE_SOURCE)(
        RECURRENCE_REVIEW_NOT_STARTED,
        cause=RECURRENCE_SOURCE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=human_id,
    )


def evaluate(payload_text: str) -> tuple[str, str]:
    try:
        payload = json.loads(payload_text)
    except ValueError:
        return "approve", ""
    if not isinstance(payload, dict) or not isinstance(session_id := payload.get("session_id"), str):
        return "approve", ""
    notice.set_warning_session_id(session_id)
    last_message = payload.get("last_assistant_message")
    texts = [
        _correction_notice(payload, session_id, last_message=last_message),
        _recurrence_notice(payload, session_id, last_message),
    ]
    text = "\n".join(text for text in texts if text)
    return ("notify", text) if text else ("approve", "")


def _adds_wi(command: str) -> bool:
    return any(
        segment.resolved
        and is_atk_command(segment.tokens)
        and segment.tokens[1:3] == ("wi", "add")
        and not {"--help", "-h"} & set(segment.tokens)
        for segment in extract_execution_segments(command)
    )


def intake_notice(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> str:
    command = tool_input.get("command")
    if (
        not session_id
        or tool_name not in ATK_SHELL_TOOLS
        or not isinstance(command, str)
        or not is_main_agent_context(payload)
        or not _adds_wi(command)
    ):
        return ""
    state = read_state(session_id)
    if termination_evidence_state.named_work(state, session_id) != _WORK:
        return ""
    launch = termination_evidence_state.named_work_input(state, session_id)
    if launch is None or _URL.search(launch) is None:
        return ""
    origin = termination_evidence_state.named_work_origin(state, session_id)
    started = operation_skills.observation(session_id, MAIN_AGENT_ID, operation_skills.INTAKE_REQUEST_SKILL)
    if started is not None and (
        origin is None or isinstance(position := started.get("position"), int) and position >= origin[1]
    ):
        return ""
    if not _claim(session_id, "intake", json.dumps([origin, launch], ensure_ascii=False)):
        return ""
    return notice.warning_formatter(INTAKE_SOURCE)(
        INTAKE_REQUEST_NOT_STARTED,
        cause=INTAKE_SOURCE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=json.dumps(origin),
    )
