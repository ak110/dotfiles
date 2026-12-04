"""明示登録の編集可否による編集ツールとcommitの保護と、巡回の統括・判断担当による書き込みの遮断。  pyfltr: allow-comment

巡回の統括は配分と検収だけを行い、製品の編集・検証・統合・公開はレーン担当と公開担当が行う。
統括が手順の範囲を越えて自分で書き込む事例が繰り返されたため、判定できる編集ツールとgitの書き込みだけを止める。
常駐スケジューラーの判断担当（環境の印`AGENT_TOOLKIT_LOOP_JUDGMENT`）は、同じ書き込みに加えて、
`decision-submit`と照会のほかのatkの操作も止める。作用はスケジューラーだけが行うためである。
"""

from __future__ import annotations

import os
import pathlib
import subprocess

from agent_toolkit._common import private_notes, process_loop_session, shell_cwd, skill_modes
from agent_toolkit._common.agents_server_tools import MCP_NAMESPACES
from agent_toolkit._common.bash_invocations import is_unknown_word
from agent_toolkit._common.delegated_session import is_delegated
from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command
from agent_toolkit._git import remote
from agent_toolkit._hooks import tool_input
from agent_toolkit._hooks.notice import NoticeText, block_formatter
from agent_toolkit._hooks.pretooluse.shell_checks_git import _GLOBAL_OPTIONS_WITH_VALUE, git_subcommand_tokens
lazy from agent_toolkit._atk import config_repositories, config_settings, managed_temp, outcome
lazy from agent_toolkit._common.diagnostic_redaction import redact_secrets
lazy from agent_toolkit._hooks.notice_render import orchestrator_repository_denial, repository_edit_restriction
lazy from agent_toolkit._hooks.notice_text import (
    COMMIT_REPOSITORY_UNRESOLVED,
    COMMIT_TARGET_FROM_ENV_UNRESOLVED,
    GIT_WORKTREE_UNCONFIRMED,
    LOOP_JUDGMENT_WRITE_DENIAL,
    ORCHESTRATOR_REPOSITORY_DENIAL_PREFIX,
    REPOSITORY_AUTHORIZATION_UNAVAILABLE,
)

_block = block_formatter("repository-protection")
# 作業ツリー・index・履歴・リモートを書き換えるgitのサブコマンド。  # pyfltr: allow-comment
# `worktree`は終わったレーンの回収に使うため含めない。  # pyfltr: allow-comment
_ORCHESTRATOR_GIT_WRITES = frozenset(
    {
        "add",
        "am",
        "apply",
        "checkout",
        "cherry-pick",
        "clean",
        "commit",
        "merge",
        "mv",
        "pull",
        "push",
        "rebase",
        "reset",
        "restore",
        "revert",
        "rm",
        "stash",
        "switch",
    }
)


def _unresolved_commit(expression: str | None, *, initialized_in_command: bool) -> str:
    details = []
    if expression:
        if "$(" in expression:
            shown = "'$(…)'"
        elif "`" in expression:
            shown = "'`…`'"
        else:
            redacted = redact_secrets(expression)
            shown = repr(redacted[:160])
            if len(redacted) > 160:
                shown += "…"
        if any(mark in expression for mark in ("$", "`", "~", "*", "?", "[", "{")) or is_unknown_word(expression):
            details.append(f"解決できなかった語: {shown}。変数やチルダ、グロブ、コマンド置換は展開しません。")
        elif not pathlib.Path(expression).is_absolute():
            details.append(f"解決できなかった語: {shown}。相対指定を解決する実行位置が不明です。")
    if initialized_in_command:
        details.append("`git init`が完了した後、実在する作業ツリーを絶対パスで指定し、別の呼び出しでcommitしてください。")
    return _block(COMMIT_REPOSITORY_UNRESOLVED, details="\n".join(details))


def _commit_target_options(options: tuple[str, ...]) -> dict[str, str]:
    paths = {}
    arguments = iter(options)
    for token in arguments:
        option, separator, value = token.partition("=")
        if token in _GLOBAL_OPTIONS_WITH_VALUE:
            value = next(arguments, "")
        elif not separator:
            continue
        if option in ("-C", "--git-dir", "--work-tree") and value:
            paths[option] = value
    return paths


def _commit_target_option(options: tuple[str, ...]) -> str | None:
    paths = _commit_target_options(options)
    return paths.get("--work-tree") or paths.get("-C") or paths.get("--git-dir")


def _unconfirmed_commit_details(options: tuple[str, ...], *, initialized_in_command: bool) -> str:
    details = []
    for option, value in _commit_target_options(options).items():
        target = pathlib.Path(value)
        if not target.is_absolute():
            continue
        if not target.exists():
            reason = "対象のパスが実在しません。"
        elif option in ("-C", "--work-tree") and target.is_dir() and config_repositories.git_storage(target) is None:
            reason = "対象がGit作業ツリーの外にあります。"
        else:
            continue
        details.append(f"指定した対象: {option} {redact_secrets(value)!r}。{reason}")
    if details and initialized_in_command:
        details.append("`git init`が完了した後、別の呼び出しでcommitしてください。")
    return "\n".join(details)


_JUDGMENT_ALLOWED_ATK = frozenset({"atk wi process-loop decision-submit"})
# 判断担当がagents_serverで使える照会。起動・送信・停止は作用のためスケジューラーだけが行う。  # pyfltr: allow-comment
_JUDGMENT_ALLOWED_AGENTS_TOOLS = frozenset({"list", "show", "start_status"})


def _judgment_allows_atk(tokens: tuple[str, ...] | list[str]) -> bool:
    words = [str(token) for token in tokens[1:]]
    if any(word in ("-h", "--help") for word in words):
        return True
    known = (
        outcome.STATE_CHANGE_COMMANDS
        | outcome.VALUE_OUTPUT_COMMANDS
        | outcome.READ_ONLY_COMMANDS
        | outcome.OUT_OF_SCOPE_COMMANDS
    )
    names = words[: next((index for index, word in enumerate(words) if word.startswith("-")), len(words))]
    for length in range(len(names), 0, -1):
        command = " ".join(("atk", *names[:length]))
        if command in known:
            return command in outcome.READ_ONLY_COMMANDS or command in _JUDGMENT_ALLOWED_ATK
    return not names


def is_orchestrator(session_id: str) -> bool:
    return process_loop_session.is_identified_process_loop_session(session_id, os.environ) and not is_delegated(os.environ)


def path_restriction(
    path: str,
    *,
    git_options: tuple[str, ...] = (),
    git_commit: bool = False,
    require_repository: bool = False,
    orchestrator: bool = False,
    judgment: bool = False,
) -> NoticeText | None:
    original = pathlib.Path(path).expanduser().absolute()

    candidates = [original, original.resolve()]
    candidates.extend(parent.parent for parent in original.parents if parent.is_symlink())
    exempt_roots = (private_notes.default_private_notes().resolve(), managed_temp.temp_root_path().resolve())
    repositories = None
    found = False
    for candidate in dict.fromkeys(candidates):
        if not git_options and not git_commit and any(candidate.is_relative_to(root) for root in exempt_roots):
            continue
        parent = candidate
        while not parent.is_dir() and parent != parent.parent:
            parent = parent.parent
        storage = config_repositories.git_storage(parent, git_options=git_options)
        if storage is None:
            continue
        found = True
        if (git_options or git_commit) and any(_isolated_within(storage, root) for root in exempt_roots):
            continue
        location = config_repositories.location_of(storage)
        if repositories is None:
            repositories = config_settings.repository_settings(check_paths=False)
        item = repositories.get(location.repo_id)
        if judgment and item:
            return LOOP_JUDGMENT_WRITE_DENIAL
        if orchestrator and item:
            return orchestrator_repository_denial(repo_id=location.repo_id)
        edit = item["edit"] if item else None
        if edit == "allow":
            continue
        return repository_edit_restriction(repo_id=location.repo_id, edit=edit)
    if require_repository and not found:
        return GIT_WORKTREE_UNCONFIRMED
    return None


def _isolated_within(storage: config_repositories.GitStorage, root: pathlib.Path) -> bool:
    if not (storage.worktree.is_relative_to(root) and storage.common_dir.is_relative_to(root)):
        return False
    if storage.origin is None:
        return True
    if pathlib.PurePosixPath(storage.origin).is_absolute() or pathlib.PureWindowsPath(storage.origin).is_absolute():
        origin_dir = config_repositories.local_bare_repository(storage.origin)
        return origin_dir is not None and origin_dir.is_relative_to(root)
    try:
        remote.normalize_remote_url(storage.origin)
    except ValueError:
        return False
    return True


def _fixed_git_base(options: tuple[str, ...]) -> pathlib.Path | None:
    base = None
    git_dir = work_tree = pathlib.Path()
    arguments = iter(options)
    for token in arguments:
        if token == "--bare" and base is None:
            return None
        option, separator, value = token.partition("=")
        if token in _GLOBAL_OPTIONS_WITH_VALUE:
            value = next(arguments)
        elif not separator:
            continue
        path = pathlib.Path(value)
        if option == "-C" and value and base is None:
            if not path.is_absolute():
                return None
            base = pathlib.Path(path.anchor)
        elif option == "--git-dir":
            git_dir = path
        elif option == "--work-tree":
            work_tree = path
    if base is None and git_dir.is_absolute() and work_tree.is_absolute():
        base = pathlib.Path(work_tree.anchor)
    return base


def check(tool_name: str, tool_input_value: dict, cwd: str, session_id: str = "") -> str | None:
    judgment = bool(os.environ.get(skill_modes.PROCESS_LOOP_JUDGMENT_ENV))
    if judgment and any(
        tool_name.startswith(prefix) and tool_name.removeprefix(prefix) not in _JUDGMENT_ALLOWED_AGENTS_TOOLS
        for prefix in MCP_NAMESPACES
    ):
        return _block(LOOP_JUDGMENT_WRITE_DENIAL)
    orchestrator = judgment or (bool(session_id) and is_orchestrator(session_id))
    paths: list[tuple[str, tuple[str, ...], bool, bool]] = []
    orchestrator_paths: list[tuple[str, tuple[str, ...]]] = []
    if tool_name == "NotebookEdit":
        path = tool_input_value.get("notebook_path")
        if isinstance(path, str) and path:
            paths.append((str(pathlib.Path(cwd) / path), (), False, False))
    elif tool_name in ATK_SHELL_TOOLS:
        command = tool_input_value.get("command")
        if not isinstance(command, str):
            return None
        repository_variables = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"}
        modified_scopes: set[tuple[object, ...]] = set()
        initialized_scopes: set[tuple[object, ...]] = set()
        for invocation, current in shell_cwd.bash_invocation_cwds(command, cwd, effects=True):
            tokens = invocation.segment.tokens
            if judgment and is_atk_command(tokens) and not _judgment_allows_atk(tokens):
                return _block(LOOP_JUDGMENT_WRITE_DENIAL)

            assignments = invocation.environment_assignments
            if tokens and tokens[0] in {"export", "declare", "typeset", "readonly"}:
                assignments = (*assignments, *tokens[1:])
            if (not invocation.execution_known or tokens and tokens[0] in {"export", "declare", "typeset", "readonly"}) and any(
                value.partition("=")[0] in repository_variables for value in assignments
            ):
                modified_scopes.add(invocation.cwd_scope)
            parsed = git_subcommand_tokens(invocation.segment)
            if parsed is None:
                continue
            if parsed[0] == "init":
                initialized_scopes.add(invocation.cwd_scope)
            commit = parsed[0] == "commit"
            orchestrator_write = orchestrator and parsed[0] in _ORCHESTRATOR_GIT_WRITES and not is_atk_command(tokens)
            if not commit and not orchestrator_write:
                continue
            # commit以外の統括向けの遮断は、対象を解決できた時だけ行う（フェイルオープン）。  # pyfltr: allow-comment
            if any(value.partition("=")[0] in repository_variables for value in invocation.environment_assignments) or any(
                invocation.cwd_scope[: len(scope)] == scope for scope in modified_scopes
            ):
                if not commit:
                    continue
                return _block(COMMIT_TARGET_FROM_ENV_UNRESOLVED)
            base = pathlib.Path(current.path)
            prefix = tokens[: len(tokens) - len(parsed[1]) - 1]
            initialized = any(invocation.cwd_scope[: len(scope)] == scope for scope in initialized_scopes)
            unknown_index = next(
                (index for index, token in enumerate(prefix) if is_unknown_word(token) or "$" in token or "`" in token), None
            )
            if unknown_index is not None:
                if not commit:
                    continue
                expression = dict(invocation.unknown_word_sources).get(unknown_index, prefix[unknown_index])
                return _unresolved_commit(expression, initialized_in_command=initialized)
            options = () if is_atk_command(tokens) else tuple(prefix[1:])
            if not current.resolved:
                fixed_base = _fixed_git_base(options)
                if fixed_base is None:
                    if not commit:
                        continue
                    expression = _commit_target_option(options) or current.unresolved_expression
                    return _unresolved_commit(expression, initialized_in_command=initialized)
                base = fixed_base
            if commit:
                paths.append((str(base), options, not current.resolved, initialized))
            else:
                orchestrator_paths.append((str(base), options))
    else:
        operations = tool_input.parse_operations(tool_name, tool_input_value, cwd)
        if operations is None:
            return None
        for operation in operations:
            paths.extend((path, (), False, False) for path in (operation.path, operation.source_path) if path)
    try:
        for path, options, require_repository, initialized in dict.fromkeys(paths):
            restriction = path_restriction(
                path,
                git_options=options,
                git_commit=tool_name in ATK_SHELL_TOOLS,
                require_repository=require_repository,
                orchestrator=orchestrator,
                judgment=judgment,
            )
            if restriction:
                if restriction is GIT_WORKTREE_UNCONFIRMED:
                    return _block(restriction, details=_unconfirmed_commit_details(options, initialized_in_command=initialized))
                return _block(restriction)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _block(REPOSITORY_AUTHORIZATION_UNAVAILABLE, details=str(error))
    for path, options in dict.fromkeys(orchestrator_paths):
        try:
            restriction = path_restriction(path, git_options=options, git_commit=True, orchestrator=True, judgment=judgment)
        except OSError, ValueError, subprocess.SubprocessError:
            continue
        if restriction and (
            restriction is LOOP_JUDGMENT_WRITE_DENIAL or restriction.body.startswith(ORCHESTRATOR_REPOSITORY_DENIAL_PREFIX)
        ):
            return _block(restriction)
    return None


def start_notice(cwd: str) -> str | None:
    """メイン・委譲先共通の開始時に編集制約と検証OSを通知する。"""
    if not cwd:
        return None
    restriction = path_restriction(cwd)
    if restriction:
        return f"{restriction.body}\n次の操作: {restriction.fix}"
    location = config_repositories.locate(pathlib.Path(cwd))
    if location is None:
        return None
    item = config_settings.repository_settings(check_paths=False).get(location.repo_id)
    if not item:
        return None
    return (
        f"repository {location.repo_id}の検証OS: {', '.join(item['platforms'])}。"
        "対象外のOSでは可能なコンパイル等だけを行い、テスト合否は対象OSのCIで判断してください。"
    )
