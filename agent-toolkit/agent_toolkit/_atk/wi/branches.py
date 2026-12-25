import argparse
import pathlib
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Literal

from agent_toolkit._atk import config as _config
from agent_toolkit._atk import config_repositories as _config_repositories
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
from agent_toolkit._git import refs as _git_refs
from agent_toolkit._git import remote as _git_remote

KEY = "target_branch"

type Registry = Mapping[str, _config_repositories.BranchSettings]
type BranchRegistration = Literal["unspecified", "registered", "unregistered", "unconfigured", "unreadable"]
_UNREADABLE_REGISTRY: Registry = MappingProxyType({})


def registry(*, strict: bool = False) -> Registry:
    try:
        return _config.repository_branch_settings()
    except (OSError, UnicodeError, ValueError) as error:
        if strict:
            raise
        _outcome.report_warning(
            f"repository登録を読めないためブランチを判定できない: {error}",
            next_action=for_error(error, hint="登録は`atk config repos list`で確かめる"),
        )
        return _UNREADABLE_REGISTRY


def stored(text: str) -> str | None:
    if KEY not in text:
        return None
    value = (parse_frontmatter(text) or ({}, ""))[0].get(KEY)
    return value if isinstance(value, str) and value else None


def effective(text: str, repo_id: str | None, branches: Registry) -> str | None:
    value = stored(text)
    if value is not None:
        return value
    settings = branches.get(repo_id or "")
    return settings.default_branch if settings is not None else None


def registration(text: str, repo_id: str | None, branches: Registry) -> BranchRegistration:
    value = stored(text)
    if value is None:
        return "unspecified"
    if branches is _UNREADABLE_REGISTRY:
        return "unreadable"
    settings = branches.get(repo_id or "")
    if settings is None:
        return "unconfigured"
    return "registered" if value in settings.branches else "unregistered"


def matches(text: str, repo_id: str | None, branch: str, branches: Registry) -> bool:
    return effective(text, repo_id, branches) == branch


def resolve_for_save(repo_id: str, requested: str | None, branches: Registry) -> str | None:
    settings = branches.get(repo_id)
    if settings is None:
        if requested is None:
            return None
        raise WebInputError(
            Check.MISTAKE.explain(f"{repo_id}はブランチを登録していないため、target_branchを指定できない: {requested}"),
            next_action=(
                f"target_branchを外すか、`atk config repos set {repo_id} --branches <名前,名前> "
                "--default-branch <名前>`でブランチを登録してから再実行する"
            ),
        )
    if requested is None:
        return settings.default_branch
    if requested not in settings.branches:
        raise WebInputError(
            Check.MISTAKE.explain(
                f"{repo_id}に登録されていないブランチ: {requested}（登録したブランチ: {', '.join(settings.branches)}）"
            ),
            next_action="登録したブランチのいずれかを指定するか、`atk config repos set`でブランチを登録してから再実行する",
        )
    return requested


AUTO = "auto"


def upstream_branch(worktree: pathlib.Path) -> str | None:

    def capture(path: pathlib.Path, args: list[str]) -> str | None:
        result = _git_command.run(["-C", str(path), *args], capture_output=True, text=True, check=False)
        return result.stdout.strip() if result.returncode == 0 else None

    resolved = _git_refs.resolve_branch(worktree, git_fn=capture, upstream=True)
    return resolved.branch if resolved is not None else None


def resolve_filter(value: str | None, repo_id: str | None, worktree: pathlib.Path | None, branches: Registry) -> str | None:
    if value != AUTO:
        return value
    settings = branches.get(repo_id or "")
    if settings is None:
        return None
    current = upstream_branch(worktree) if worktree is not None else None
    if current in settings.branches:
        return current
    raise WebInputError(
        Check.MISTAKE.explain(
            f"{repo_id}の作業ツリーが追跡するブランチ{current or '（解決不能）'}は登録したものではない"
            f"（登録したブランチ: {', '.join(settings.branches)}）"
        ),
        next_action=(
            "登録したブランチを追跡する作業ツリー（`git worktree add <パス> -b <名前> --track origin/<ブランチ>`など）で"
            "起動し直すか、`--target-branch <ブランチ>`でブランチを指定する"
        ),
    )


def requested_filter(args: argparse.Namespace, repo_ids: tuple[str, ...], branches: Registry) -> str | None:
    value = getattr(args, "target_branch", None)
    if value != AUTO:
        return value
    if len(repo_ids) != 1:
        raise WebInputError(
            Check.MISTAKE.explain("--target-branch autoは対象repositoryが1つの場合だけ使える"),
            next_action="--target-repoへ作業ツリーのパスを1つ指定するか、--target-branchへブランチの名前を指定する",
        )
    raw = args.target_repo[0] if isinstance(args.target_repo, list) and args.target_repo else args.target_repo
    worktree: pathlib.Path | None = None
    if isinstance(raw, str) and (local_path := _git_remote.existing_local_path(raw)) is not None:
        worktree = local_path.resolve()
    elif raw is None or getattr(args, "target_repo_defaulted", False):
        toplevel = _git_command.run(["rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
        worktree = pathlib.Path(toplevel.stdout.strip()) if toplevel.returncode == 0 else None
    return resolve_filter(AUTO, repo_ids[0], worktree, branches)


def target_branch(metadata: dict[str, Any], repo_id: object, registry: Registry) -> str | None:
    stored = metadata.get(KEY)
    if isinstance(stored, str) and stored:
        return stored
    settings = registry.get(repo_id) if isinstance(repo_id, str) else None
    return settings.default_branch if settings is not None else None
