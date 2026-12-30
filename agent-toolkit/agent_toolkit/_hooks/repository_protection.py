from __future__ import annotations

import pathlib
import subprocess

from agent_toolkit._common import git_invocation, private_notes, shell_cwd
from agent_toolkit._common.bash_invocations import is_unknown_word
from agent_toolkit._common.git_options import GLOBAL_OPTIONS_WITH_VALUE
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS
from agent_toolkit._hooks import tool_input
from agent_toolkit._hooks.notice import NoticeText, block_formatter
from agent_toolkit._hooks.pretooluse.shell_checks_git import git_subcommand_tokens
lazy from agent_toolkit._atk import config_repositories, config_settings, managed_temp
lazy from agent_toolkit._hooks.notice_render import repository_edit_restriction
lazy from agent_toolkit._hooks.notice_text import REPOSITORY_AUTHORIZATION_UNAVAILABLE

_block = block_formatter("repository-protection")
_READ_ONLY_COMMIT_OPTIONS = frozenset({"--help", "-h", "--dry-run"})


def path_restriction(
    path: str,
    *,
    git_options: tuple[str, ...] = (),
    git_commit: bool = False,
) -> NoticeText | None:
    return _Inspection(git_options).restriction(path, git_commit=git_commit)


class _Inspection:
    def __init__(self, git_options: tuple[str, ...] = ()) -> None:
        self.git_options = git_options
        self.storages: dict[pathlib.Path, config_repositories.GitStorage | None] = {}
        self.repositories: config_repositories.Repositories | None = None

    def storage(self, path: pathlib.Path) -> config_repositories.GitStorage | None:
        if path not in self.storages:
            self.storages[path] = config_repositories.git_storage(path, git_options=self.git_options)
        return self.storages[path]

    def item(self, repo_id: str) -> config_repositories.RepositoryEntry | None:
        if self.repositories is None:
            self.repositories = config_settings.repository_settings(check_paths=False)
        return self.repositories.get(repo_id)

    def restriction(self, path: str, *, git_commit: bool = False) -> NoticeText | None:
        original = pathlib.Path(path).expanduser().absolute()

        candidates = [original, original.resolve()]
        candidates.extend(parent.parent for parent in original.parents if parent.is_symlink())
        exempt_roots = (private_notes.default_private_notes().resolve(), managed_temp.temp_root_path().resolve())
        for candidate in dict.fromkeys(candidates):
            if not self.git_options and not git_commit and any(candidate.is_relative_to(root) for root in exempt_roots):
                continue
            parent = candidate
            while not parent.is_dir() and parent != parent.parent:
                parent = parent.parent
            storage = self.storage(parent)
            if storage is None:
                continue
            if (self.git_options or git_commit) and any(_isolated_within(storage, root) for root in exempt_roots):
                continue
            location = config_repositories.location_of(storage)
            item = self.item(location.repo_id)
            edit = item["edit"] if item else None
            if edit == "allow":
                continue
            return repository_edit_restriction(repo_id=location.repo_id, edit=edit)
        return None


def _isolated_within(storage: config_repositories.GitStorage, root: pathlib.Path) -> bool:
    """コミットは複製の中に留まるため`origin`は問わない。 pyfltr: allow-comment(判断の理由)"""
    return storage.worktree.is_relative_to(root) and storage.common_dir.is_relative_to(root)


def _fixed_git_base(options: tuple[str, ...]) -> pathlib.Path | None:
    base = None
    git_dir = work_tree = pathlib.Path()
    arguments = iter(options)
    for token in arguments:
        if token == "--bare" and base is None:
            return None
        option, separator, value = token.partition("=")
        if token in GLOBAL_OPTIONS_WITH_VALUE:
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
    paths: list[tuple[str, tuple[str, ...]]] = []
    if tool_name == "NotebookEdit":
        path = tool_input_value.get("notebook_path")
        if isinstance(path, str) and path:
            paths.append((str(pathlib.Path(cwd) / path), ()))
    elif tool_name in ATK_SHELL_TOOLS:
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
            if any(option in _READ_ONLY_COMMIT_OPTIONS for option, _ in git_invocation.git_commit_options(parsed[1])):
                continue
            if any(value.partition("=")[0] in repository_variables for value in invocation.environment_assignments) or any(
                invocation.cwd_scope[: len(scope)] == scope for scope in modified_scopes
            ):
                continue
            base = pathlib.Path(current.path)
            prefix = tokens[: len(tokens) - len(parsed[1]) - 1]
            if any(is_unknown_word(token) or "$" in token or "`" in token for token in prefix):
                continue
            options = git_invocation.git_global_options(invocation.segment) or ()
            if not current.resolved:
                fixed_base = _fixed_git_base(options)
                if fixed_base is None:
                    continue
                base = fixed_base
            paths.append((str(base), options))
    else:
        operations = tool_input.parse_operations(tool_name, tool_input_value, cwd)
        if operations is None:
            return None
        for operation in operations:
            paths.extend((path, ()) for path in (operation.path, operation.source_path) if path)
    try:
        for path, options in dict.fromkeys(paths):
            restriction = path_restriction(
                path,
                git_options=options,
                git_commit=tool_name in ATK_SHELL_TOOLS,
            )
            if restriction:
                return _block(restriction, check=Check.AUTHORITY)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _block(REPOSITORY_AUTHORIZATION_UNAVAILABLE, details=str(error), check=Check.AUTHORITY)
    return None


def start_notice(cwd: str) -> str | None:
    if not cwd:
        return None
    inspection = _Inspection()
    restriction = inspection.restriction(cwd)
    if restriction:
        return f"{restriction.body}\n次の操作: {restriction.fix}"
    # 編集の可否は上で決まっている。ここから先の失敗は、検証OSを示せないだけである。 pyfltr: allow-comment(判断の理由)
    try:
        storage = inspection.storage(pathlib.Path(cwd).absolute())
        if storage is None:
            return None
        location = config_repositories.location_of(storage)
        item = inspection.item(location.repo_id)
    except OSError, ValueError, subprocess.SubprocessError:
        return None
    if not item:
        return None
    return (
        f"repository {location.repo_id}の検証OS: {', '.join(item['platforms'])}。"
        "対象外のOSでは可能なコンパイル等だけを行い、テスト合否は対象OSのCIで判断してください。"
    )
