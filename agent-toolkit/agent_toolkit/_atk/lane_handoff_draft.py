"""ブランチで渡す時に、WIをマージ用AWIへ変える下書き。 pyfltr: allow-comment(判断の理由)"""

from __future__ import annotations

import dataclasses
import pathlib
import typing
from collections.abc import Iterable, Mapping, Sequence

from agent_toolkit._atk import lane_merge_preflight, lane_records
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification, sync
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING, WI_TYPE_AWI
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import remote


@dataclasses.dataclass(frozen=True)
class Draft:
    branch: str
    ref: str
    report: str
    texts: Mapping[str, str]
    checks: Mapping[str, str]


def read_texts(names: Iterable[str], notes: pathlib.Path) -> dict[str, str]:
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
        return {wi: entries.entry_path(notes, wi).read_text(encoding="utf-8") for wi in names}


def _summary(tree: pathlib.Path, base: str, head: str) -> str:
    subjects = lane_records.git(tree, "log", "--no-merges", "--reverse", "--format=- %s", f"{base}..{head}")
    return f"変更の要点:\n{subjects}"


def _merge_texts(
    finished: Sequence[str],
    record: Mapping[str, typing.Any],
    texts: Mapping[str, str],
    tree: pathlib.Path,
    branch: str,
    report: str,
) -> dict[str, str]:
    target = remote.resolve_repo_identifier(str(tree))
    if not target:
        raise ValueError("originから対象リポジトリを確定できない")
    checks: dict[str, str] = {}
    problems: list[lane_merge_preflight.Problem] = []
    for wi in finished:
        data, body = frontmatter.parse_frontmatter(texts[wi]) or ({}, "")
        if (
            data.get("state") != WI_STATE_PROCESSING
            or remote.resolve_repo_identifier(str(data.get("target_repo", ""))) != target
            or data.get("type") != WI_TYPE_AWI
            or "merge_branch" in data
        ):
            raise ValueError(f"ブランチで渡せるのは、同じリポジトリで処理中の通常のAWIだけである: {wi}")
        text = frontmatter.serialize_frontmatter({**data, "merge_branch": branch}, body)
        problem = lane_merge_preflight.problem(wi, f"{text}\n\n{report}\n", tree, record["base_branch"])
        if problem is not None:
            problems.append(problem)
            continue
        inputs = merge_verification.merge_input(text)
        assert inputs is not None
        _, _, local, workflow = merge_verification.validate_input(inputs)
        if local is not None:
            raise ValueError("ブランチで渡す時は、手元の検証でCIを代替できない")
        checks[workflow] = text
    if problems:
        raise ActionableError(
            "\n".join(problem.reason for problem in problems),
            next_action="。".join(dict.fromkeys(problem.next_action for problem in problems)),
        )
    return checks


def branch_prefix(record: Mapping[str, typing.Any]) -> str:
    return f"handoff/{record['lane']}-"


def prepare(
    finished: Sequence[str],
    returned: Sequence[str],
    record: Mapping[str, typing.Any],
    tree: pathlib.Path,
    base: str,
    head: str,
    result: str | None,
    notes: pathlib.Path,
) -> Draft:
    branch = f"{branch_prefix(record)}{head}"
    ref = f"refs/heads/{branch}"
    report = (result or "").strip() or _summary(tree, base, head)
    texts = read_texts([*finished, *returned], notes)
    for wi in returned:
        if (frontmatter.parse_frontmatter(texts[wi]) or ({}, ""))[0].get("state") != WI_STATE_PROCESSING:
            del texts[wi]
    checks = _merge_texts(finished, record, texts, tree, branch, report)
    lane_records.git(tree, "check-ref-format", ref)
    return Draft(branch, ref, report, texts, checks)
