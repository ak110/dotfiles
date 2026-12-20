"""`lane-run`がそのまま取り込めるマージ用AWIを選び、採用メモを組む。  pyfltr: allow-comment

外す条件の根拠は`docs/development/design-process-loop-llm-orchestrator.md`「1件を進めるコマンド」にある。
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import typing
from collections.abc import Callable, Mapping

from agent_toolkit._atk import lane_deferred, lane_merge_groups, lane_records
from agent_toolkit._atk.wi import branches, frontmatter, user_comment
from agent_toolkit._common import private_notes

_SHARED_BRANCHES = frozenset({"main", "master", "develop"})
_BUG_RECORDS = ("類似見直し", "再発防止")
_REASON_LENGTH = 200
_EVIDENCE_HEADING = re.compile(r"^## +(.*(?:検証|レビュー|原因分析).*?)\s*$", re.MULTILINE)


class _Excluded(ValueError):
    """取り込まずに担当へ渡す理由。  pyfltr: allow-comment"""


class Candidate(typing.TypedDict):
    wi: str
    branch: str
    head: str


class Exclusion(typing.TypedDict):
    wi: str
    reason: str


class Selection(typing.TypedDict):
    included: list[Candidate]
    excluded: list[Exclusion]


def _shared_branches(worktree: pathlib.Path, base_branch: str, repository: object) -> set[str]:
    settings = branches.registry().get(str(repository))
    registered = {settings.default_branch, *settings.branches} if settings else set()
    remote = lane_records.git(worktree, "for-each-ref", "--format=%(symref:lstrip=3)", "refs/remotes/origin/HEAD")
    return {base_branch, remote, *_SHARED_BRANCHES, *registered}


def preflight(text: str, worktree: pathlib.Path, base_branch: str) -> tuple[str, str]:
    data, body = frontmatter.parse_frontmatter(text) or ({}, "")
    branch = str(data.get("merge_branch", "")).strip()
    if branch.startswith("release/") or branch in _shared_branches(worktree, base_branch, data.get("target_repo")):
        raise _Excluded(f"merge_branchが共有ブランチ: {branch}")
    if user_comment.has_user_comment(text):
        raise _Excluded("ユーザーコメントがある")
    if data.get("kind") == "bug" and (
        missing := [name for name in _BUG_RECORDS if not re.search(rf"^[\s*+`-]*{name}[*`]*[:：]", body, re.MULTILINE)]
    ):
        raise _Excluded(f"不具合の記録の行がない: {'・'.join(missing)}")
    return branch, body


def _candidate(
    wi: str,
    text: str,
    worktree: pathlib.Path,
    base_branch: str,
    verify_merge: Callable[[str, str], object],
    heads: dict[str, str],
) -> Candidate:
    branch, body = preflight(text, worktree, base_branch)
    try:
        if branch not in heads:
            lane_records.git(worktree, "fetch", "--no-tags", "origin", f"refs/heads/{branch}")
            heads[branch] = lane_records.git(worktree, "rev-parse", "FETCH_HEAD")
        head = heads[branch]
    except (ValueError, subprocess.SubprocessError) as error:
        raise _Excluded(f"merge_branchを取得できない: {error}") from error
    if head not in body:
        raise _Excluded(f"取得した先端が本文に書かれていない: {head}")
    try:
        verify_merge(wi, head)
    except ValueError as error:
        raise _Excluded(f"verify-mergeが成功しない: {error}") from error
    return {"wi": wi, "branch": branch, "head": head}


def select(
    texts: Mapping[str, str],
    worktree: pathlib.Path,
    base_branch: str,
    verify_merge: Callable[[str, str], object],
) -> Selection:
    """項目ごとに取り込めるかを確かめ、取り込むcommitと、外した理由に分ける。

    `verify_merge`は`atk wi verify-merge`を実行し、成功しなければ`ValueError`を送出する。  pyfltr: allow-comment
    """
    included: list[Candidate] = []
    excluded: list[Exclusion] = []
    missing = lane_merge_groups.missing(private_notes.default_private_notes(), texts)
    heads: dict[str, str] = {}
    keys = {wi: lane_merge_groups.branch_key(text) for wi, text in texts.items()}
    for wi, text in texts.items():
        if absent := missing.get(keys[wi]):
            excluded.append({"wi": wi, "reason": f"同じmerge_branchの割当が不足: {'・'.join(sorted(absent))}"})
            continue
        try:
            included.append(_candidate(wi, text, worktree, base_branch, verify_merge, heads))
        except _Excluded as reason:
            excluded.append({"wi": wi, "reason": " ".join(str(reason).split())[:_REASON_LENGTH]})
    failed = {keys[row["wi"]]: row["wi"] for row in excluded}
    for item in included:
        if other := failed.get(keys[item["wi"]]):
            excluded.append({"wi": item["wi"], "reason": f"同じmerge_branchで外した項目: {other}"})
    included = [item for item in included if keys[item["wi"]] not in failed]
    traced = {
        item["wi"]: lane_deferred.wi_commits(worktree, f"refs/heads/{base_branch}", item["head"]).keys() for item in included
    }
    # 外した項目を含む項目を外すと、それを含む別の項目も外れうるため、増えなくなるまで繰り返す。  pyfltr: allow-comment
    while mixed := {
        item["wi"]: carried for item in included if (carried := traced[item["wi"]] & {left["wi"] for left in excluded})
    }:
        included = [item for item in included if item["wi"] not in mixed]
        excluded += [
            {"wi": wi, "reason": f"外した項目のcommitを含む: {'・'.join(sorted(carried))}"} for wi, carried in mixed.items()
        ]
    return {"included": included, "excluded": excluded}


def excluded_text(selection: Selection) -> str:
    """外した項目と理由を、報告の要約へ足す1文で返す。なければ空。  pyfltr: allow-comment"""
    if not (excluded := selection["excluded"]):
        return ""
    return f"外した{len(excluded)}件: " + "、".join(f"{item['wi']}（{item['reason']}）" for item in excluded)


def adoption_note(item: Candidate, text: str) -> str:
    sections = "・".join(f"「{name}」" for name in _EVIDENCE_HEADING.findall(text))
    return (
        f"lane-runで、検証とレビューを終えたブランチを取り込んだ。\n取り込んだcommit: {item['head']}（{item['branch']}）\n"
        f"検証・レビュー・原因分析: 本文の{sections or '記載'}"
    )
