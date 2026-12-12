"""完了報告を送達した後に自動終了の要求を呼ばずに終えるターンを止め、呼び出しを求める。  pyfltr: allow-comment

対話で`add-awi-by-user`・`implement`・`process-user-comments`を選んだ場合に、
同じターンに`send_to_user`の`kind: "completion"`の送達が成功したのに`atk agents-exit-session --after-completion`を
呼んでいなければ遮断する。呼び出しの手順は完了報告の手順書にだけあり、手順書を読まずに報告を送った会話では
呼び出しが漏れた（2026年11月26日から30日の`add-awi-by-user`の19会話中15会話）。
終了するかの判定は呼び出されたコマンドと終了時の判定に任せ、ここでは呼び出しだけを求める。

作業の種類、作業の続きであること、待ちの有無のいずれかを記録から確認できないときは遮断しない。
作業の選択が残っていても、選択の根拠の入力より後で今回のターンより前に完了報告の送達が
成功していれば、選んだ作業は終わったものとして扱う。

委譲先での実行可否: Claude Codeのメインだけを対象とし、サブエージェント・委譲先・Codex・Antigravityは判定しない。
"""

from __future__ import annotations

import json
import os
import re
lazy from typing import Any

lazy from agent_toolkit._common import completion_exit, session_state
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import block_formatter
lazy from agent_toolkit._hooks.notice_text import COMPLETION_EXIT_REQUIRED
lazy from agent_toolkit._hooks.stop_session import parse_stop_session
lazy from agent_toolkit._hooks.termination_evidence_state import (
    STATE_KEY,
    _current_work,
    _last_decision,
    active_work,
    active_work_origin,
)
lazy from agent_toolkit._hooks.transcript_scan import read_stop_transcript

TARGET_WORKS = frozenset({"add-awi-by-user", "implement", "process-user-comments"})


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    if (
        payload.get("stop_hook_active") is True
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not is_main_agent_context(payload)
        # 自動終了の対象外の起動では、呼んでも終了しないため求めない。 pyfltr: allow-comment
        or completion_exit.state_path(os.environ.get(completion_exit.LAUNCH_ENV, "")) is None
        or completion_exit.DISABLE_ENV in os.environ
    ):
        return "approve", ""
    source = payload.get("transcript_path")
    if not isinstance(source, str) or not source:
        return "approve", ""
    state = session_state.read_state(session_id)
    if state.get(session_state.PROCESS_WI_STATE_KEY) or active_work(state, session_id) not in TARGET_WORKS:
        return "approve", ""
    if not _requires_exit_call(state, session_id, source):
        return "approve", ""
    return "block", block_formatter("completion_exit_gate")(COMPLETION_EXIT_REQUIRED)


def _requires_exit_call(state: dict[str, Any], session_id: str, source: str) -> bool:
    origin = active_work_origin(state, session_id)
    if origin is None or origin[0] != source:
        return False
    snapshot = read_stop_transcript(source)
    named_line = _line_at(source, origin[1])
    if snapshot is None or named_line is None:
        return False
    entries = [entry for _, entry in sorted(snapshot.entries_by_line.items())]
    named_index = sum(1 for line in snapshot.entries_by_line if line < named_line)
    start = completion_exit.current_turn_start(entries)
    if start < named_index or not completion_exit.current_reports(entries, session=session_id):
        return False
    if completion_exit.has_delivered_result(entries[named_index:start]):
        return False
    turn = entries[start:]
    return not (_exit_requested(session_id, turn) or _waits(state, turn))


def _line_at(source: str, offset: int) -> int | None:
    try:
        with open(source, "rb") as stream:
            prefix = stream.read(offset)
    except OSError:
        return None
    return prefix.count(b"\n") if len(prefix) == offset else None


def _tool_uses(turn: list[dict]) -> list[dict]:
    return [
        block
        for entry, block in completion_exit.conversation_tool_blocks(turn)
        if entry.get("type") == "assistant" and block.get("type") == "tool_use"
    ]


def _input_text(block: dict) -> str:
    # REPLの中の呼び出しは引数の構造が固定されないため、入力の全体を文字列として照合する。 pyfltr: allow-comment
    return json.dumps(block.get("input"), ensure_ascii=False)


def _exit_requested(session_id: str, turn: list[dict]) -> bool:
    if any(
        "agents-exit-session" in (text := _input_text(block)) and "--after-completion" in text for block in _tool_uses(turn)
    ):
        return True
    path = completion_exit.state_path(os.environ.get(completion_exit.LAUNCH_ENV, ""))
    recorded = completion_exit.read_state(path) if path is not None else {}
    return recorded.get("session") == session_id and recorded.get("status") in ("requested", "approved", "exiting")


_COMPACTION_TOOL = "mcp__plugin_agent-toolkit_agents_server__compact_conversation"
# REPLの中の呼び出しは`tools["<名前>"](...)`の形だけを予約とみなし、名前を含む検索や読み取りを除く。 pyfltr: allow-comment
_REPL_COMPACTION_CALL = re.compile(re.escape(_COMPACTION_TOOL) + r"""\\?["']\]\s*\(""")


def _reserves_compaction(block: dict, text: str) -> bool:
    if block.get("name") == _COMPACTION_TOOL:
        return True
    return block.get("name") == "REPL" and _REPL_COMPACTION_CALL.search(text) is not None


def _waits(state: dict[str, Any], turn: list[dict]) -> bool:
    """今回のターンに回答・承認・ユーザー作業待ちの証拠があるか、判定不能なときに真を返す。  pyfltr: allow-comment"""
    asked: set[str] = set()
    answered: set[str] = set()
    after_report = False
    for entry, block in completion_exit.conversation_tool_blocks(turn):
        if block.get("type") == "tool_result" and isinstance(identifier := block.get("tool_use_id"), str):
            answered.add(identifier)
            continue
        if entry.get("type") != "assistant" or block.get("type") != "tool_use":
            continue
        text = _input_text(block)
        if block.get("name") == "AskUserQuestion":
            # 完了報告より前に回答を受け取った質問は、報告の時点で待ちではない。 pyfltr: allow-comment
            if after_report:
                return True
            asked.add(str(block.get("id")))
        elif "uwi" in text and "wi add" in text:
            return True
        elif _reserves_compaction(block, text):
            # 圧縮の予約は会話を続ける意思で、終了の判定（session_exit.ts）も予約中は終了しない。 pyfltr: allow-comment
            return True
        elif completion_exit.completion_call(block) is not None:
            after_report = True
    if asked - answered:
        return True
    data = state.get(STATE_KEY)
    if not isinstance(data, dict) or not isinstance(data.get("works"), dict):
        return True
    current = _current_work(data)
    return current is not None and _last_decision(current[1]) == "wait"
