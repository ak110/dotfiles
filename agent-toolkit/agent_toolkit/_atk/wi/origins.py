from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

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


class Node(NamedTuple):
    is_awi: bool
    parents: list[str]


def trace(requested: Iterable[str], load: Callable[[list[str]], dict[str, Node]]) -> dict[str, list[str]]:
    """元のAWIがない報告への返信から作ったAWIは、親をたどってもAWIに着かないので、そのAWI自身を元とする。
    pyfltr: allow-comment(判断の理由)
    """
    nodes: dict[str, Node] = {}
    first = list(dict.fromkeys(requested))
    pending = first
    while pending:
        nodes |= load(pending)
        pending = list(dict.fromkeys(name for parent in pending for name in nodes[parent].parents if name not in nodes))
    return {name: _roots(name, nodes, frozenset()) for name in first}


def _roots(name: str, nodes: dict[str, Node], below: frozenset[str]) -> list[str]:
    node = nodes[name]
    path = below | {name}
    found = [root for parent in node.parents if parent not in path for root in _roots(parent, nodes, path)]
    if found or not node.is_awi or not path.isdisjoint(node.parents):
        return list(dict.fromkeys(found))
    return [name]


def resolve(notes: Path, requested: list[str]) -> list[str]:
    def load(batch: list[str]) -> dict[str, Node]:
        if any(not re.fullmatch(r"\d{8}-\d{6}-\d+\.md", name) for name in batch):
            raise WebInputError(Check.MISTAKE.explain("元のWI名が不正"), next_action="--from-wiに年月日から.mdまで指定する")
        rows, missing = entries.read_named_entries(notes, [(name, name) for name in batch], target_repo=None)
        if missing:
            raise WebInputError(
                Check.MISTAKE.explain(f"元のWIが見つからない: {missing[0]}"),
                next_action="元のWI名を確認し、別の端末で登録した時は同期後に同じ指定でやり直す",
            )
        return {
            path.name: Node(kind == "awi", parents((frontmatter.parse_frontmatter(text) or ({}, ""))[0]))
            for path, _, text, _, kind in rows
        }

    traced = trace(requested, load)
    for name, roots in traced.items():
        if not roots:
            raise WebInputError(
                Check.MISTAKE.explain(f"{name}には元のAWIがない"),
                next_action="このUWIを指定から外し、ほかに元がなければ--from-wi noneを指定する。回答から作るAWIはproposal_idにanswer/とUWI名を記す",
            )
    if not traced:
        raise WebInputError(Check.MISTAKE.explain("元のAWIを特定できない"), next_action="--from-wiに元のAWI名を直接指定する")
    return list(dict.fromkeys(root for roots in traced.values() for root in roots))
