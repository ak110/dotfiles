"""明示登録の編集可否による編集ツールとcommitの保護。"""

from __future__ import annotations

import pathlib
import shlex
import subprocess

from agent_toolkit._common import private_notes, shell_cwd
from agent_toolkit._common.bash_invocations import is_unknown_word
from agent_toolkit._common.shell_tokens import is_atk_command
from agent_toolkit._git import remote
from agent_toolkit._hooks import tool_input
from agent_toolkit._hooks.notice import block_formatter
from agent_toolkit._hooks.pretooluse.shell_checks_git import _GLOBAL_OPTIONS_WITH_VALUE, git_subcommand_tokens
lazy from agent_toolkit._atk import config_repositories, config_settings, managed_temp

_block = block_formatter("repository-protection")
_UNRESOLVED_COMMIT = "コミット先のリポジトリを解決できない。"


def _unresolved_commit() -> str:
    return _block(
        _UNRESOLVED_COMMIT,
        fix="作業ディレクトリと`git -C`の値を実在する絶対パスで指定して再実行してください。",
    )


def _guidance(repo_id: str, edit: str | None) -> str:
    quoted = shlex.quote(repo_id)
    if edit == "awi":
        return (
            "直接編集せず、`agent-toolkit:atk-mode/playbooks/wi-drafting.md`を全文読んでください。"
            f"同書の手順に従い、対象リポジトリに`{repo_id}`を指定してAWIを投入してください（cloneは不要）。"
        )
    if edit == "deny":
        return "編集せず、必要な変更をユーザーへ報告してください。"
    return (
        "未登録のため、`agent-toolkit:atk-mode/playbooks/confirmation.md`"
        f"「未登録リポジトリの編集」に従って登録を確認してください。"
        f"承認後に`atk config repos add {quoted} --edit allow`を実行してください。"
    )


def path_restriction(
    path: str,
    *,
    git_options: tuple[str, ...] = (),
    git_commit: bool = False,
    require_repository: bool = False,
) -> tuple[str, str] | None:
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
        edit = item["edit"] if item else None
        if edit == "allow":
            continue
        return (
            f"repository {location.repo_id}は{edit or '未登録（既定deny）'}のため直接編集できない。",
            _guidance(location.repo_id, edit),
        )
    if require_repository and not found:
        return (
            _UNRESOLVED_COMMIT,
            "対象が実在するGit作業ツリーであることを確認して再実行してください。",
        )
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


def check(tool_name: str, tool_input_value: dict, cwd: str) -> str | None:
    paths: list[tuple[str, tuple[str, ...], bool]] = []
    if tool_name == "NotebookEdit":
        path = tool_input_value.get("notebook_path")
        if isinstance(path, str) and path:
            paths.append((str(pathlib.Path(cwd) / path), (), False))
    elif tool_name == "Bash":
        command = tool_input_value.get("command")
        if not isinstance(command, str):
            return None
        repository_variables = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"}
        modified_scopes: set[tuple[object, ...]] = set()
        for invocation, current in shell_cwd.bash_invocation_cwds(command, cwd, effects=True):
            tokens = invocation.segment.tokens

            assignments = invocation.environment_assignments
            if tokens and tokens[0] in {"export", "declare", "typeset", "readonly"}:
                assignments = (*assignments, *tokens[1:])
            if (not invocation.execution_known or tokens and tokens[0] in {"export", "declare", "typeset", "readonly"}) and any(
                value.partition("=")[0] in repository_variables for value in assignments
            ):
                modified_scopes.add(invocation.cwd_scope)
            parsed = git_subcommand_tokens(invocation.segment)
            if parsed is None or parsed[0] != "commit":
                continue
            if any(value.partition("=")[0] in repository_variables for value in invocation.environment_assignments) or any(
                invocation.cwd_scope[: len(scope)] == scope for scope in modified_scopes
            ):
                return _block(
                    "環境変数で変更されたコミット先のリポジトリを解決できない。",
                    fix="対象の指定には`git -C`か`--git-dir`を使い、対象を選ぶ環境変数の代入を外して再実行してください。",
                )
            base = pathlib.Path(current.path)
            prefix = tokens[: len(tokens) - len(parsed[1]) - 1]
            if any(is_unknown_word(token) or "$" in token or "`" in token for token in prefix):
                return _unresolved_commit()
            options = () if is_atk_command(tokens) else tuple(prefix[1:])
            if not current.resolved:
                fixed_base = _fixed_git_base(options)
                if fixed_base is None:
                    return _unresolved_commit()
                base = fixed_base
            paths.append((str(base), options, not current.resolved))
    else:
        operations = tool_input.parse_operations(tool_name, tool_input_value, cwd)
        if operations is None:
            return None
        for operation in operations:
            paths.extend((path, (), False) for path in (operation.path, operation.source_path) if path)
    try:
        for path, options, require_repository in dict.fromkeys(paths):
            restriction = path_restriction(
                path, git_options=options, git_commit=tool_name == "Bash", require_repository=require_repository
            )
            if restriction:
                return _block(restriction[0], fix=restriction[1])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _block(
            "リポジトリの編集可否を確認できない。",
            fix="`atk config repos list`で設定の診断を確認し、登録を直して再実行してください。",
            details=str(error),
        )
    return None


def start_notice(cwd: str) -> str | None:
    """メイン・委譲先共通の開始時に編集制約と検証OSを通知する。"""
    if not cwd:
        return None
    restriction = path_restriction(cwd)
    if restriction:
        return restriction[0] + "\n次の操作: " + restriction[1]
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
