"""担当を起動する準備で`<役割名>.subagent.md`の本文を読む操作に、`<役割名>.parent.md`と入力一覧の取得を案内する。

振り返りの準備（`session-review-prepare`の`definition-body-read`）は、Codexの実行セルや静的な展開値まで記録から
復元する重い解析を使う。毎回のツール呼び出しで動くこの判定は、hookの通常経路が既に使う読み取り対象の解析
（`shell_file_reads`）に限り、同じ解析の読込を避ける。
pyfltr: allow-comment

リポジトリの原本（Gitが追跡しているか、未追跡で無視されていない作成中の役割文書）を読むのは編集・レビュー・照合であり、
サブエージェント（hook入力に`agent_id`がある呼び出し）が読むのは組み込み委譲の正規の経路であるため、
どちらも警告しない。委譲先が自分の役割（登録の`task_role`、無ければ依頼文が名指す役割文書）を読むのも警告しない。作業ツリー内でもGitに無視される配布先は対象に残す。
読者別探索の担当がagents_serverの保存した成果物のコピー（managed-tempの比較資料）を読むのもレビューであり、警告しない。
"""

from __future__ import annotations

import os
import pathlib

lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common import delegated_session, session_registry, shell_cwd
lazy from agent_toolkit._common.shell_file_reads import bash_read_paths
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, resolve_hook_agent_id
lazy from agent_toolkit._hooks.notice import NoticeText
lazy from agent_toolkit._hooks.pretooluse.notices import _llm_notice

_SUFFIX = ".subagent.md"
_ROLES_DIRECTORY = ("skills", "delegate", "roles")
_READ_TOOLS = frozenset({"Read", "read_file"})
_GIT_TIMEOUT_SECONDS = 5.0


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


def _git_tracked(document: pathlib.Path) -> bool:
    listed = git_command.optional_stdout(
        ["ls-files", "--cached", "--others", "--exclude-standard", "--", document.name],
        document.parent,
        timeout=_GIT_TIMEOUT_SECONDS,
    )
    return bool(listed and listed.strip())


def _saved_reader_material(document: pathlib.Path) -> bool:
    try:
        relative = pathlib.Path(os.path.abspath(document)).relative_to(managed_temp.temp_root_path())
    except ValueError, OSError, managed_temp.ManagedTempError:
        return False
    parts = relative.parts
    return (
        len(parts) > 3
        and parts[0].startswith(f"{managed_temp.READER_MATERIALS_PREFIX}-")
        and parts[2] in {"head", "base", "diff"}
    )


def _own_launch(session_id: str) -> tuple[str | None, tuple[str, ...]] | None:
    if not delegated_session.is_delegated(os.environ):
        return None
    try:
        resolution = session_registry.resolve(session_id)
    except OSError, ValueError:
        return None
    info = resolution.resume_info or resolution.handoff_info
    if info is None:
        return None
    launch = info.launch_info
    return launch.task_role, (launch.prompt, *launch.followup_prompts)


def _is_own_role(document: pathlib.Path, own: tuple[str | None, tuple[str, ...]] | None) -> bool:
    if own is None:
        return False
    task_role, prompts = own
    if task_role is not None:
        return pathlib.PurePath(task_role).name.removesuffix(_SUFFIX) == document.name.removesuffix(_SUFFIX)
    return any(document.name in prompt for prompt in prompts)


def subagent_definition_read_notice(tool_name: str, tool_input: dict, cwd: str, session_id: str, payload: object) -> str | None:
    if resolve_hook_agent_id(payload) != MAIN_AGENT_ID:
        return None
    documents = _role_documents(tool_name, tool_input, cwd)
    if not documents:
        return None
    own = _own_launch(session_id)
    for document in documents:
        role = document.name.removesuffix(_SUFFIX)
        if _is_own_role(document, own) or _saved_reader_material(document) or _git_tracked(document):
            continue
        parent = document.with_name(f"{role}.parent.md")
        inputs = f"`{parent}`の一覧と" if parent.is_file() else ""
        return _llm_notice(
            NoticeText(
                f"起動の準備では`{document.name}`を読まない。",
                f"入力は{inputs}`atk run-script delegation-prompt -- --kind inputs <役割名>`で決め、"
                "形式は`start`で確認します。",
            ),
            tag="warn",
            removable_cause=True,
        )
    return None
