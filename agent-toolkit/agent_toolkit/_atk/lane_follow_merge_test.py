"""`atk lane integrate`が作った追随mergeだけで統合を採用することを実Gitで確かめる。  pyfltr: allow-comment

euryaleの試走で、統合先が進んだ統合の報告（承認HEADへの追随merge）を上申し、統合済みのWIを受付へ戻した。
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_report
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection
from agent_toolkit._testing.lane_support import _create, _invoke


def _git(repo: pathlib.Path, *argv: str) -> str:
    return git_repository.git_output(repo, *argv)


def _commit(repo: pathlib.Path, files: dict[str, str | None], message: str) -> str:
    for name, text in files.items():
        if text is None:
            _git(repo, "rm", "-q", name)
        else:
            (repo / name).write_text(text, encoding="utf-8")
            _git(repo, "add", name)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def lane(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    manifest = tmp_path / "integration.json"
    wis = [{"name": "20261023-000000-001.md", "commands": []}]
    manifest.write_text(json.dumps({"plans": [], "wis": wis, "verification": [[sys.executable, "-c", "pass"]]}))
    return {"repo": repo, "record": record, "worktree": pathlib.Path(record["worktree"]), "manifest": manifest}


def _integrate(lane: dict[str, Any], capsys: pytest.CaptureFixture[str], head: str, *extra: str) -> tuple[int, str]:
    code, _, stderr = _invoke(capsys, *_integration_args(lane["record"], lane["repo"], lane["manifest"], head), *extra)
    return code, stderr


def _stored(lane: dict[str, Any]) -> dict[str, Any]:
    return json.loads(pathlib.Path(lane["record"]["record_path"]).read_text(encoding="utf-8"))


def _merged_from(lane: dict[str, Any], approved: str) -> str | None:
    head = _git(lane["worktree"], "rev-parse", "HEAD")
    report = lane_report.LaneReport(lane_id="lane-01", phase="integrated", head=head, summary="統合", integrated_head=head)
    return lane_report.facts(_stored(lane), report, approved).merged_from


def test_facts_adopt_the_follow_merge_that_integrate_made(lane: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    approved = _commit(lane["worktree"], {"feature.txt": "成果\n"}, "成果")
    _commit(lane["repo"], {"upstream.txt": "先行統合\n"}, "先行統合")
    code, stderr = _integrate(lane, capsys, approved)
    assert code == 0, stderr
    head = _git(lane["worktree"], "rev-parse", "HEAD")
    assert _git(lane["repo"], "rev-parse", "main") == head != approved
    (recorded,) = _stored(lane)["follow_merges"]
    assert (recorded["head"], recorded["merge"]) == (approved, head)

    assert _merged_from(lane, approved) == approved


def test_integrate_records_no_merge_for_a_rename_conflict_resolved_by_hand(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    worktree, repo = lane["worktree"], lane["repo"]
    shared = _commit(worktree, {"shared.txt": "共有\n"}, "共有")
    _git(repo, "merge", "-q", "--ff-only", shared)
    approved = _commit(worktree, {"shared.txt": None, "lane.txt": "共有\n"}, "レーンの改名")
    _commit(repo, {"shared.txt": None, "target.txt": "共有\n"}, "統合先の改名")
    code, _ = _integrate(lane, capsys, approved)
    assert code != 0
    assert "follow_merges" not in _stored(lane)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-q", "--no-edit")
    resolved = _git(worktree, "rev-parse", "HEAD")
    assert (worktree / "lane.txt").exists() and (worktree / "target.txt").exists()
    code, stderr = _integrate(lane, capsys, resolved, "--restart-review")
    assert code == 0, stderr
    assert _git(repo, "rev-parse", "main") == resolved
    assert "follow_merges" not in _stored(lane)
    assert _merged_from(lane, approved) is None


def test_follow_merges_chain_across_restarted_integrations() -> None:
    """統合先がさらに進んで統合をやり直した時の2回目の追随も、記録をたどって承認HEADへ届く。  pyfltr: allow-comment"""
    approved, first, second, other = "a" * 40, "b" * 40, "c" * 40, "d" * 40
    record = {
        "follow_merges": [
            {"head": other, "base": "e" * 40, "merge": "f" * 40},
            {"head": approved, "base": "e" * 40, "merge": first},
            {"head": first, "base": "e" * 40, "merge": second},
        ]
    }
    assert lane_report._merged_from(record, approved, second) == approved  # pylint: disable=protected-access
    assert lane_report._merged_from(record, approved, approved) is None  # pylint: disable=protected-access
    assert lane_report._merged_from(record, other, second) is None  # pylint: disable=protected-access


@pytest.mark.parametrize("shape", ["side-branch", "side-branch-then-follow", "hand-merge"])
def test_merges_the_integrate_did_not_make_are_not_adopted(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str], shape: str
) -> None:
    worktree, repo = lane["worktree"], lane["repo"]
    approved = _commit(worktree, {"feature.txt": "成果\n"}, "成果")
    if shape == "hand-merge":
        _commit(repo, {"upstream.txt": "先行統合\n"}, "先行統合")
        _git(worktree, "merge", "-q", "--no-edit", "main")
    else:
        _git(worktree, "checkout", "-q", "-b", "side")
        _commit(worktree, {"side.txt": "承認外\n"}, "承認外の変更")
        _git(worktree, "checkout", "-q", "-")
        _git(worktree, "merge", "-q", "--no-ff", "--no-edit", "side")
        if shape == "side-branch-then-follow":
            _commit(repo, {"upstream.txt": "先行統合\n"}, "先行統合")
    code, stderr = _integrate(lane, capsys, _git(worktree, "rev-parse", "HEAD"))
    assert code == 0, stderr
    # 承認外のmergeも統合先へ入った（fast-forward済み）後に照合する。  # pyfltr: allow-comment
    assert _git(repo, "rev-parse", "main") == _git(worktree, "rev-parse", "HEAD")
    assert len(_stored(lane).get("follow_merges", [])) == (shape == "side-branch-then-follow")
    assert _merged_from(lane, approved) is None
