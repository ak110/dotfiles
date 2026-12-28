from __future__ import annotations

import re
from pathlib import Path

from agent_toolkit._atk.wi import entries, frontmatter
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check

KEY = "origin_awi"


def names(data: dict[str, object]) -> list[str]:
    value = data.get(KEY)
    return [name for name in value if isinstance(name, str)] if isinstance(value, list) else []


def parents(data: dict[str, object]) -> list[str]:
    result = names(data)
    observed = data.get("observes")
    if isinstance(observed, str):
        result.append(observed)
    proposal = data.get("proposal_id")
    if isinstance(proposal, str) and proposal.startswith("answer/"):
        result.append(proposal.split("/", 2)[1])
    return result


def resolve(notes: Path, requested: list[str]) -> list[str]:
    pending = list(requested)
    visited: set[str] = set()
    roots: list[str] = []
    while pending:
        batch = list(dict.fromkeys(name for name in pending if name not in visited))
        if not batch:
            break
        if any(not re.fullmatch(r"\d{8}-\d{6}-\d+\.md", name) for name in batch):
            raise WebInputError(Check.MISTAKE.explain("元のWI名が不正"), next_action="--from-wiに年月日から.mdまで指定する")
        visited.update(batch)
        rows, missing = entries.read_named_entries(notes, [(name, name) for name in batch], target_repo=None)
        if missing:
            raise WebInputError(
                Check.MISTAKE.explain(f"元のWIが見つからない: {missing[0]}"),
                next_action="元のWI名を確認し、別の端末で登録した時は同期後に同じ指定でやり直す",
            )
        pending = []
        for path, _, text, _, kind in rows:
            data, _ = frontmatter.parse_frontmatter(text) or ({}, "")
            if sources := parents(data):
                pending.extend(sources)
            elif kind == "awi":
                roots.append(path.name)
            else:
                raise WebInputError(
                    Check.MISTAKE.explain(f"{path.name}には元のAWIがない"),
                    next_action="このUWIを指定から外し、ほかに元がなければ--from-wi noneを指定する。回答から作るAWIはproposal_idにanswer/とUWI名を記す",
                )
    if not roots:
        raise WebInputError(Check.MISTAKE.explain("元のAWIを特定できない"), next_action="--from-wiに元のAWI名を直接指定する")
    return roots
