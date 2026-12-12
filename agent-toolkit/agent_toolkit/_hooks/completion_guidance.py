"""完了報告と自動終了の手順を持つ作業で、WIを保存・更新した直後に完了報告の残りの工程を案内する。  pyfltr: allow-comment

`implement`はマージ用AWIをキューへ戻した直後、`add-awi-by-user`と`process-user-comments`は
`--dry-run`のない`atk wi add`・`atk wi edit`・`atk wi return-to-inbox`が成功した直後に、
未保存の原稿の保存、未処理の是正の解消、完了報告の書式・送達と自動終了の要点を届ける。
手順書を開かずに報告を書いて終える会話（2026年11月30日の2件、12月6日の`add-awi-by-user`）で、残りの工程へ届かせるためである。

ユーザーが明示の起動で作業を名指しした会話に限り、`process-wi`・`process-loop`の自律処理、
他の作業、作業を判定できない会話では出さない。
巡回中の保存を終了へ導くと、`process-loop`の終了条件と衝突するためである。
中止の後始末や途中の保存でも同じ操作を使うため、文面は完了で終える場合に限る条件付きにする。
会話の中で保存を繰り返すので、全文は会話で1回だけ届け、以後は対象のWI名を添えた要点の1行にする。
同じ文面の再配送は通知の共通の重複抑止に任せる。
"""

from __future__ import annotations

import pathlib
from collections.abc import Sequence

lazy from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
lazy from agent_toolkit._atk.wi.uwi_scan import private_notes_root
lazy from agent_toolkit._common import session_state, wi_layout
lazy from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context
lazy from agent_toolkit._hooks.background_tasks_launches import is_background_bash_response
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import NoticeText, stage_delivery
lazy from agent_toolkit._hooks.notice_render import completion_guidance
lazy from agent_toolkit._hooks.termination_evidence_state import named_work

_IMPLEMENT = "implement"
_SAVING_WORKS = frozenset({"add-awi-by-user", "process-user-comments"})
_SAVING_SUBCOMMANDS = frozenset({"add", "edit", "return-to-inbox"})
_STATE_INBOX = "inbox"
_STATE_KEY = "completion_guidance"
_FULL_KEY = "full"
_OPTIONS_WITH_VALUE = frozenset(
    {
        "--target-repo",
        "--body-file",
        "--draft-base",
        "--cooldown-until",
        "--cooldown-reason",
        "--move-user-comment",
        "--opening-output",
    }
)


def _wi_operations(command: str, subcommands: frozenset[str]) -> list[tuple[str, list[str]]]:
    """`--dry-run`・ヘルプを除く`atk wi <subcommands>`ごとに、サブコマンドと引数のWI名を返す。  pyfltr: allow-comment"""
    operations: list[tuple[str, list[str]]] = []
    for segment in extract_execution_segments(command):
        tokens = [str(token) for token in segment.tokens]
        if not segment.resolved or not is_atk_command(tokens) or tokens[1:2] != ["wi"] or tokens[2:3] == []:
            continue
        subcommand = tokens[2]
        if subcommand not in subcommands or {"--help", "-h", "--dry-run"} & set(tokens):
            continue
        names: list[str] = []
        arguments = iter(tokens[3:])
        for token in arguments:
            if token in _OPTIONS_WITH_VALUE:
                next(arguments, None)
            elif not token.startswith("-") and token.endswith(".md"):
                names.append(token)
        operations.append((subcommand, names))
    return operations


def _added_names(payload: dict) -> list[str]:
    """`atk wi add`が標準出力の字下げ行に示した保存先からWI名を返す。書式が変わっても案内は出す。  pyfltr: allow-comment"""
    response = payload.get("tool_response")
    stdout = response.get("stdout") if isinstance(response, dict) else response
    if not isinstance(stdout, str):
        return []
    return [
        pathlib.PurePath(line.strip()).name
        for line in stdout.splitlines()
        if line.startswith("  ") and not line.startswith("   ") and line.endswith(".md") and " " not in line.strip()
    ]


def _is_released_merge_awi(root: pathlib.Path, name: str) -> bool:
    try:
        path = wi_layout.entry_path(root, name)
        parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ActionableError:
        return False
    if parsed is None:
        return False
    metadata = parsed[0]
    return bool(metadata.get("merge_branch")) and metadata.get("state") == _STATE_INBOX


def _released_merge_awis(command: str) -> list[str]:
    names = [name for _, operation_names in _wi_operations(command, frozenset({"return-to-inbox"})) for name in operation_names]
    if not names:
        return []
    root = private_notes_root()
    if root is None:
        return []
    return [name for name in dict.fromkeys(names) if _is_released_merge_awi(root, name)]


def notice_body(payload: dict, session_id: str, tool_name: str, tool_input: dict, event_name: str) -> NoticeText | None:
    """対象の作業でWIを保存・更新した直後なら、残りの工程の案内本文を返す。  pyfltr: allow-comment"""
    command = tool_input.get("command")
    if (
        event_name != "PostToolUse"
        or tool_name not in ATK_SHELL_TOOLS
        or not isinstance(command, str)
        or not any(subcommand in command for subcommand in _SAVING_SUBCOMMANDS)
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not is_main_agent_context(payload)
        or is_background_bash_response(payload)
    ):
        return None
    state = session_state.read_state(session_id)
    if state.get(session_state.PROCESS_WI_STATE_KEY):
        return None
    work = named_work(state, session_id)
    if work == _IMPLEMENT:
        released = _released_merge_awis(command)
        if not released:
            return None
        return _notice(session_id, state, released=released)
    elif work in _SAVING_WORKS:
        operations = _wi_operations(command, _SAVING_SUBCOMMANDS)
        if not operations:
            return None
        saved = [name for _, names in operations for name in names]
        if any(subcommand == "add" for subcommand, _ in operations):
            saved += _added_names(payload)
        return _notice(session_id, state, saved=list(dict.fromkeys(saved)))
    return None


def _notice(session_id: str, state: dict, *, released: Sequence[str] = (), saved: Sequence[str] = ()) -> NoticeText:
    guidance = state.get(_STATE_KEY)
    if isinstance(guidance, dict) and guidance.get(_FULL_KEY):
        return completion_guidance(released=released, saved=saved, short=True)
    notice = completion_guidance(released=released, saved=saved)
    # 全文が実際に配送されたときだけ、以後を1行にする。  pyfltr: allow-comment
    stage_delivery(notice.body, session_id, _STATE_KEY, _FULL_KEY, "delivered")
    return notice
