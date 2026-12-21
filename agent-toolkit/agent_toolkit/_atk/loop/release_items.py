"""公開先の履歴と、採用したAWIの処理結果を突き合わせる。  pyfltr: allow-comment"""

import bisect
import re
import subprocess
from collections.abc import Sequence
from typing import TypedDict

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.serve.entry_index import IndexedEntry
from agent_toolkit._atk.wi import sections
from agent_toolkit._git import command


def _pending_commits() -> dict[str, list[str]]:
    result = {}
    settings = config_settings.repository_settings(read_only=True)
    repos = {repo.repo_id: repo.worktree for repo in config_settings.resolve_configured_repositories(settings=settings)}
    for repo, directory in repos.items():
        refs = command.run(
            ["for-each-ref", "--format=%(refname)", "refs/remotes/origin"],
            cwd=directory,
            check=True,
            capture_output=True,
            text=True,
        )
        if not {"refs/remotes/origin/develop", "refs/remotes/origin/master"}.issubset(refs.stdout.splitlines()):
            continue
        # 別の場所で進んだ公開を見落とさず、並行する取得のFETCH_HEADを上書きしない。  # pyfltr: allow-comment
        command.run(
            [
                "fetch",
                "--atomic",
                "--no-write-fetch-head",
                "--no-tags",
                "--no-recurse-submodules",
                "origin",
                "refs/heads/master:refs/remotes/origin/master",
                "refs/heads/develop:refs/remotes/origin/develop",
            ],
            cwd=directory,
            check=True,
            capture_output=True,
            timeout=15,
        )
        commits = command.run(
            ["rev-list", "refs/remotes/origin/master..refs/remotes/origin/develop"],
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


def collect(entries: Sequence[IndexedEntry]) -> dict[str, list[ReleaseItem]] | None:
    try:
        pending = _pending_commits()
        items: dict[str, list[ReleaseItem]] = {repo: [] for repo in pending}
        for entry in entries:
            repo = entry.metadata.get("target_repo")
            if entry.state != "adopted" or entry.kind != "awi" or not isinstance(repo, str) or not pending.get(repo):
                continue
            commits = pending[repo]
            if "対応commit:" not in entry.body:
                continue
            result = sections.h2_sections(entry.text).get("処理結果", "")
            for oid in re.findall(r"^- 対応commit: ([0-9a-f]{7,64})$", result, re.MULTILINE):
                index = bisect.bisect_left(commits, oid)
                if index < len(commits) and commits[index].startswith(oid):
                    items[repo].append({"filename": entry.path.name, "title": sections.title(entry.text)})
                    break
    except OSError, ValueError, subprocess.SubprocessError:
        return None
    return items
