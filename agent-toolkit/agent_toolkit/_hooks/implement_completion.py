"""作業`implement`でマージ用AWIの保留を解いた直後に、完了報告の残りの工程を案内する。  pyfltr: allow-comment

`implement`の完了の直前にメインが必ず実行する`atk wi unhold`の結果と一緒に、
未保存の原稿の保存、要求ごとの結果の確認、完了報告の送達と自動終了の要点を届ける。
手順書を開かずに報告を書いて終える会話（2026年11月30日の2件）で、残りの工程へ届かせるためである。

ユーザーが明示の起動で`implement`を名指しした会話に限り、`process-wi`・`process-loop`の自律処理、
他の作業、作業を判定できない会話では出さない。
巡回中の保留解除を終了へ導くと、`process-loop`の終了条件と衝突するためである。
中止の後始末でも保留を戻すため、文面は完了で終える場合に限る条件付きにする。
"""

from __future__ import annotations

import os
import pathlib

lazy from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
lazy from agent_toolkit._atk.wi.uwi_scan import private_notes_root
lazy from agent_toolkit._common import session_state, wi_layout
lazy from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context
lazy from agent_toolkit._hooks.background_tasks_launches import is_background_bash_response
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.termination_evidence_state import named_work

_WORK = "implement"
_SOURCE = "implement"
_STATE_INBOX = "inbox"


def _unheld_names(command: str) -> list[str]:
    names: list[str] = []
    for segment in extract_execution_segments(command):
        tokens = [str(token) for token in segment.tokens]
        if not segment.resolved or not is_atk_command(tokens) or tokens[1:3] != ["wi", "unhold"]:
            continue
        if "--help" in tokens or "-h" in tokens:
            continue
        arguments = iter(tokens[3:])
        for token in arguments:
            if token == "--target-repo":
                next(arguments, None)
            elif not token.startswith("-") and token.endswith(".md"):
                names.append(token)
    return names


def _is_released_implement_awi(root: pathlib.Path, name: str) -> bool:
    try:
        path = wi_layout.entry_path(root, name)
        parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ActionableError:
        return False
    if parsed is None:
        return False
    metadata = parsed[0]
    return metadata.get("source") == _SOURCE and metadata.get("state") == _STATE_INBOX


def notice_body(payload: dict, session_id: str, tool_name: str, tool_input: dict, event_name: str) -> str | None:
    """`implement`の会話で`source: implement`のAWIの保留を解いた直後なら、残りの工程の案内本文を返す。  pyfltr: allow-comment"""
    command = tool_input.get("command")
    if (
        event_name != "PostToolUse"
        or tool_name not in ATK_SHELL_TOOLS
        or not isinstance(command, str)
        or "unhold" not in command
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not is_main_agent_context(payload)
        or is_background_bash_response(payload)
        or os.environ.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") == "1"
    ):
        return None
    names = _unheld_names(command)
    if not names:
        return None
    state = session_state.read_state(session_id)
    if state.get(session_state.PROCESS_WI_STATE_KEY) or named_work(state, session_id) != _WORK:
        return None
    root = private_notes_root()
    if root is None:
        return None
    released = [name for name in dict.fromkeys(names) if _is_released_implement_awi(root, name)]
    if not released:
        return None
    return (
        "完了で終える場合は、`agent-toolkit:report-to-user/SKILL.md`「工程」に従い、"
        "未保存のWI原稿を先に保存し（工程3）、作業契約の要求ごとの結果を確かめ（工程5）、"
        '完了報告を`send_to_user`の`kind: "completion"`で送って送達の成功を確かめてから、'
        "最後のツール呼び出しとして`atk agents-exit-session --after-completion`を実行してください（工程7）。"
        f"保留を解いた`source: implement`のAWI: {'、'.join(released)}"
    )
