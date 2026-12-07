"""担当を起動する準備で`<役割名>.subagent.md`の本文を読む操作に、`<役割名>.parent.md`と入力一覧の取得を案内する。

振り返りの準備（`session-review-prepare`の`definition-body-read`）は、Codexの実行セルや静的な展開値まで記録から
復元する重い解析を使う。毎回のツール呼び出しで動くこの判定は、hookの通常経路が既に使う読み取り対象の解析
（`shell_file_reads`）に限り、同じ解析の読込を避ける。
pyfltr: allow-comment
"""

from __future__ import annotations

import os
import pathlib

lazy from agent_toolkit._common import delegated_session, session_registry, shell_cwd
lazy from agent_toolkit._common.shell_file_reads import bash_read_paths
lazy from agent_toolkit._hooks.notice import NoticeText
lazy from agent_toolkit._hooks.pretooluse.notices import _llm_notice

_SUFFIX = ".subagent.md"
_ROLES_DIRECTORY = ("skills", "delegate", "roles")
_READ_TOOLS = frozenset({"Read", "read_file"})


def _role_documents(tool_name: str, tool_input: dict, cwd: str) -> list[pathlib.Path]:
    if tool_name in _READ_TOOLS:
        path = tool_input.get("file_path", tool_input.get("path"))
        candidates = [pathlib.Path(path)] if isinstance(path, str) else []
    else:
        command = tool_input.get("command")
        if not isinstance(command, str) or _SUFFIX not in command:
            return []
        candidates = [
            path for paths in bash_read_paths(command, cwd, include_partial=True, include_piped=True) for path in paths
        ]
        candidates.extend(_head_tail_paths(command, cwd))
    return [path for path in candidates if path.name.endswith(_SUFFIX) and path.parent.parts[-3:] == _ROLES_DIRECTORY]


def _head_tail_paths(command: str, cwd: str) -> list[pathlib.Path]:
    """共有の読み取り解析が扱わない`head`・`tail`の本文の出力を、静的に確定できる対象に限って返す。pyfltr: allow-comment"""
    paths = []
    for invocation, current in shell_cwd.bash_invocation_cwds(command, cwd):
        tokens = invocation.segment.tokens
        if not invocation.execution_known or not tokens or pathlib.PurePath(tokens[0]).name not in {"head", "tail"}:
            continue
        skip = False
        for token in tokens[1:]:
            if skip:
                skip = False
            elif token in {"-n", "-c"}:
                skip = True
            elif not token.startswith("-") and token.endswith(_SUFFIX):
                path = pathlib.Path(token).expanduser()
                paths.append(path if path.is_absolute() else pathlib.Path(current.path) / path)
    return paths


def _own_role(session_id: str) -> str | None:
    if not delegated_session.is_delegated(os.environ):
        return None
    try:
        resolution = session_registry.resolve(session_id)
    except OSError, ValueError:
        return None
    info = resolution.resume_info or resolution.handoff_info
    return info.launch_info.task_role if info is not None else None


def subagent_definition_read_notice(tool_name: str, tool_input: dict, cwd: str, session_id: str) -> str | None:
    documents = _role_documents(tool_name, tool_input, cwd)
    if not documents:
        return None
    own = _own_role(session_id)
    for document in documents:
        role = document.name.removesuffix(_SUFFIX)
        if role == own:
            continue
        parent = document.with_name(f"{role}.parent.md")
        return _llm_notice(
            NoticeText(
                f"起動の準備では`{document.name}`を読まない。",
                f"入力は`{parent}`の一覧と`atk run-script delegation-prompt`で決め、形式の確認は`start`に任せてください。",
            ),
            tag="warn",
            removable_cause=True,
        )
    return None
