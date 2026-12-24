from __future__ import annotations

import pathlib

from agent_toolkit._atk import config_repositories, config_settings, publisher
from agent_toolkit._atk.wi import branches
lazy from agent_toolkit._atk import merge_queue_settings


def repositories() -> dict[str, config_repositories.RepositoryEntry]:
    settings = config_settings.repository_settings(check_paths=False)
    return {repo: item for repo, item in settings.items() if item["process_loop"] and item.get("path")}


def responsible(repo: str) -> bool:
    owner = publisher.get_publisher(repo)
    return owner is None or owner == publisher.here()


def merge_queue_of(repo: str) -> tuple[str, merge_queue_settings.Settings] | None:
    item, settings = repositories().get(repo), branches.registry().get(repo)
    if item is None or settings is None:
        return None
    branch = settings.default_branch
    config = merge_queue_settings.settings(pathlib.Path(item["path"]), f"refs/remotes/origin/{branch}")
    return None if config is None else (branch, config)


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
