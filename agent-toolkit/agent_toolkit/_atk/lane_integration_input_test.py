"""前回の検証の失敗を、次の検証へ渡す条件を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_steps, run_command
from agent_toolkit._testing import git_repository


@pytest.mark.parametrize(
    "case",
    [
        "narrowed",
        "other-argv",
        "succeeded",
        "timed-out",
        "signal",
        "failure",
        "same-head",
        "not-ancestor",
        "unknown-head",
        "unreadable",
    ],
)
def test_previous_failure_is_handed_only_for_same_or_ancestor_candidate(tmp_path: pathlib.Path, case: str) -> None:
    """前回の同じ段が同じargvの試験の失敗で終わり、そのHEADが今のHEADかその祖先の時だけ渡す。  pyfltr: allow-comment"""
    repo = git_repository.init_repository(tmp_path / "repo", files={"a.txt": "1\n"}, commit_message="基点")
    first = git_repository.git_output(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("2\n", encoding="utf-8")
    second = git_repository.commit_all(repo, "修正")
    sibling = git_repository.git_output(repo, "commit-tree", f"{first}^{{tree}}", "-p", first, "-m", "合成し直した候補")
    argv = ["checker", "--integration", first]
    observed: dict[str, Any] = {
        "argv_digest": run_command.argv_digest(["other"] if case == "other-argv" else argv),
        "child_exit_code": 0 if case == "succeeded" else 1,
        "timed_out": case == "timed-out",
        "signal": 15 if case == "signal" else None,
        "failure": "保存に失敗" if case == "failure" else None,
        "git_head": {"same-head": second, "not-ancestor": sibling, "unknown-head": "0" * 40}.get(case, first),
    }
    previous = tmp_path / "record.json"
    previous.write_text("{" if case == "unreadable" else json.dumps(observed), encoding="utf-8")
    record = {"previous_integration": {"results": {"verification-project-0": {"record_path": str(previous)}}}}

    handed = lane_integration_steps._previous_failure(record, {}, "verification-project-0", argv, repo)  # noqa: SLF001

    assert handed == (str(previous) if case in {"narrowed", "same-head"} else None)
    assert lane_integration_steps._previous_failure(record, {}, "verification-project-1", argv, repo) is None  # noqa: SLF001
