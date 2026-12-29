from __future__ import annotations

import pathlib
from collections.abc import Mapping

from agent_toolkit._atk.wi import entries, frontmatter
from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote


def branch_key(text: str) -> tuple[str, str]:
    data, _ = frontmatter.parse_frontmatter(text) or ({}, "")
    repo = str(data.get("target_repo", ""))
    branch = str(data.get("merge_branch", "")).strip()
    return (remote.resolve_repo_identifier(repo) or repo) if branch else repo, branch


def missing(notes: pathlib.Path, texts: Mapping[str, str]) -> dict[tuple[str, str], set[str]]:
    keys = {key for text in texts.values() if (key := branch_key(text))[1]}
    result: dict[tuple[str, str], set[str]] = {}
    if keys:
        for path, _, text, _, _ in entries.iter_entries(notes, WI_ACTIVE_STATES, None, "awi", indexed=True, archive_states=()):
            if path.name in texts:
                continue
            if (key := branch_key(text)) in keys:
                result.setdefault(key, set()).add(path.name)
    return result


def require_complete(notes: pathlib.Path, available: Mapping[str, str]) -> None:
    if absent := missing(notes, available):
        details = "、".join(f"{branch}: {'・'.join(sorted(wis))}" for (_, branch), wis in absent.items())
        raise ValueError(
            Check.MISTAKE.explain(f"同じmerge_branchの未終了のWIが不足（{details}）。組の全件を同じレーンに割り当てる")
        )
