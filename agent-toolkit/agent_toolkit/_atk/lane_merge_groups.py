"""同じリポジトリで同じ一時ブランチを指す未終了のAWIを一緒に扱う。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
from collections.abc import Mapping

from agent_toolkit._atk.wi import deferred_merge, entries, frontmatter
from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES
from agent_toolkit._common.rejection import Check


def branch_key(text: str) -> tuple[str, str]:
    data, _ = frontmatter.parse_frontmatter(text) or ({}, "")
    return str(data.get("target_repo", "")), str(data.get("merge_branch", "")).strip()


def missing(notes: pathlib.Path, texts: Mapping[str, str]) -> dict[tuple[str, str], set[str]]:
    """割当候補から漏れた同じ組のWIを返す。通常のAWIだけなら全件を調べない。

    反映後の観測だけを残すWIは実装commitを記録済みで観測だけを待ち、組の残りと一緒に割り当てて統合する工程が無い。
    そのため組の割当・統合・取り込みのどれでも不足と数えない。
    pyfltr: allow-comment
    """
    keys = {key for text in texts.values() if (key := branch_key(text))[1]}
    result: dict[tuple[str, str], set[str]] = {}
    if keys:
        for path, _, text, _, _ in entries.iter_entries(notes, WI_ACTIVE_STATES, None, "awi", indexed=True):
            if path.name in texts or deferred_merge.observation_only(text):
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
