import bisect
import subprocess
from collections.abc import Sequence
from typing import TypedDict

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import process_loop_release, sections
from agent_toolkit._atk.wi.entry_index import IndexedEntry
from agent_toolkit._git import command


def _pending_commits() -> dict[str, list[str]]:
    result = {}
    settings = config_settings.repository_settings(read_only=True)
    repos = {repo.repo_id: repo.worktree for repo in config_settings.resolve_configured_repositories(settings=settings)}
    for repo, directory in repos.items():
        if (release := process_loop_release.settings(directory)) is None:
            continue
        source, target = (f"refs/remotes/origin/{branch}" for branch in (release.source, release.target))
        command.run(
            [
                "fetch",
                "--atomic",
                "--no-write-fetch-head",
                "--no-tags",
                "--no-recurse-submodules",
                "origin",
                f"refs/heads/{release.target}:{target}",
                f"refs/heads/{release.source}:{source}",
            ],
            cwd=directory,
            check=True,
            capture_output=True,
            timeout=15,
        )
        commits = command.run(
            ["rev-list", f"{target}..{source}"],
            cwd=directory,
            check=True,
            capture_output=True,
            text=True,
        )
        result[repo] = sorted(commits.stdout.splitlines())
    return result


class ReleaseItem(TypedDict):
    filename: str
    title: str


def _pending(commits: list[str], oid: str) -> bool:
    index = bisect.bisect_left(commits, oid)
    return index < len(commits) and commits[index].startswith(oid)


def collect(entries: Sequence[IndexedEntry]) -> dict[str, list[ReleaseItem]] | None:
    try:
        pending = _pending_commits()
        items: dict[str, list[ReleaseItem]] = {repo: [] for repo in pending}
        for entry in entries:
            repo = entry.metadata.get("target_repo")
            if entry.state != "adopted" or entry.kind != "awi" or not isinstance(repo, str) or not pending.get(repo):
                continue
            commits = pending[repo]
            if not any(_pending(commits, oid) for oid in sections.commit_candidates(entry.body)):
                continue
            if any(_pending(commits, oid) for oid in sections.adopted_commits(entry.text)):
                items[repo].append({"filename": entry.path.name, "title": sections.title(entry.text)})
    except OSError, ValueError, subprocess.SubprocessError:
        return None
    return items
