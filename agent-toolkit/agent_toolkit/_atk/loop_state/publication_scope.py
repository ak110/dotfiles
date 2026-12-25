from __future__ import annotations

import pathlib

from agent_toolkit._atk import config_repositories, config_settings, publisher
from agent_toolkit._atk.wi import branches
from agent_toolkit._git import command as git_command
lazy from agent_toolkit._atk import merge_queue_settings

_ORIGIN = "refs/remotes/origin/"


class UndecidedTargetError(ValueError):
    pass


def repositories() -> dict[str, config_repositories.RepositoryEntry]:
    settings = config_settings.repository_settings(check_paths=False)
    return {repo: item for repo, item in settings.items() if item["process_loop"] and item.get("path")}


def responsible(repo: str) -> bool:
    owner = publisher.get_publisher(repo)
    return owner is None or owner == publisher.here()


def merge_target(repo: str) -> str | None:
    """`origin/HEAD`は、変更を入れる先と違うブランチを指すことがあるため、使わない。 pyfltr: allow-comment(判断の理由)"""
    if (settings := branches.registry().get(repo)) is not None:
        return settings.default_branch
    if (item := repositories().get(repo)) is None:
        return None
    argv = ["-C", item["path"], "rev-parse", "--symbolic-full-name", "@{u}"]
    found = git_command.run(argv, capture_output=True, text=True, check=False)
    ref = found.stdout.strip()
    return ref.removeprefix(_ORIGIN) if found.returncode == 0 and ref.startswith(_ORIGIN) else None


def merge_queue_of(repo: str) -> tuple[str, merge_queue_settings.Settings] | None:
    """統合先を決められない時は、マージキューを使わない場合と区別して`UndecidedTargetError`にする。

    pyfltr: allow-comment(判断の理由)
    """
    if (item := repositories().get(repo)) is None:
        return None
    path, branch = pathlib.Path(item["path"]), merge_target(repo)
    config = merge_queue_settings.settings(path, "HEAD" if branch is None else f"{_ORIGIN}{branch}")
    if config is None:
        return None
    if branch is None:
        raise UndecidedTargetError(
            "マージキューの統合先を決められない。"
            f"{path}のブランチの追跡先を`git branch --set-upstream-to=origin/<統合先>`で決めるか、"
            f"`atk config repos set {repo} --branches <名前,名前> --default-branch <統合先>`でブランチを登録する"
        )
    return branch, config


def publishing_place() -> bool:
    try:
        owner = publishing_owner()
        return owner is None or owner == publisher.here()
    except OSError, ValueError:
        return True


def publishing_owner() -> publisher.Publisher | None:
    return next(iter(publisher.registered()), None)


def release_due_here() -> bool:
    try:
        return any(responsible(repo) for repo in repositories())
    except OSError, ValueError, RuntimeError:
        return False
