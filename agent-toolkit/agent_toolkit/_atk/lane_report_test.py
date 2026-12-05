"""`atk lane report`が形とGitの事実を確かめてから保存し、誤りでは保存しないことを実際のGitで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import subprocess
import time
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_report
from agent_toolkit._atk.loop import machine, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._testing import git_repository


def _git(repo: pathlib.Path, *argv: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def lane(tmp_path: pathlib.Path) -> dict[str, Any]:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    _git(repo, "branch", "lane-branch")
    _git(repo, "checkout", "-q", "lane-branch")
    (repo / "calc.py").write_text("def sub(a, b):\n    return a - b\n", encoding="utf-8")
    _git(repo, "add", "calc.py")
    _git(repo, "commit", "-qm", "subを足す")
    _git(repo, "checkout", "-q", "main")
    record = tmp_path / "lanes" / "s" / "lane-01.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"lane": "lane-01", "repo": str(repo), "branch": "lane-branch", "base_branch": "main"}))
    return {"repo": repo, "record": record, "head": _git(repo, "rev-parse", "lane-branch"), "tmp": tmp_path}


def _report(lane: dict[str, Any], capsys: pytest.CaptureFixture[str], **fields: Any) -> tuple[int, str, list[pathlib.Path]]:
    body = {"lane_id": "lane-01", "phase": "plan_ready", "head": lane["head"], "summary": "計画を作った", **fields}
    source = lane["tmp"] / "report.json"
    source.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(SystemExit) as ended:
        atk.main(["lane", "report", "--record", str(lane["record"]), "--file", str(source)])
    output = capsys.readouterr()
    assert isinstance(ended.value.code, int)
    saved = sorted((lane["record"].parent / "reports").glob("*.json"))
    return ended.value.code, output.out + output.err, saved


def test_saves_a_report_whose_head_is_the_lane_tip(lane: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    code, output, saved = _report(lane, capsys)
    assert code == 0
    assert [json.loads(path.read_text())["phase"] for path in saved] == ["plan_ready"]
    assert str(saved[0]) in output


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"head": "0" * 40}, "先端と異なる"),
        ({"lane_id": "lane-02"}, "所有登録のレーン"),
        ({"phase": "integration_ready"}, "reviewが無い"),
        ({"phase": "integrated"}, "integrated_headが無い"),
        ({"phase": "plan_ready", "extra": 1}, "報告の形が誤り"),
    ],
)
def test_rejects_without_saving(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str], fields: dict[str, Any], reason: str
) -> None:
    code, output, saved = _report(lane, capsys, **fields)
    assert code == 1
    assert reason in output
    assert saved == []


def test_integrated_requires_the_base_branch_to_contain_the_head_and_a_finalized_integration(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, output, saved = _report(lane, capsys, phase="integrated", integrated_head=lane["head"])
    assert (code, saved) == (1, [])
    assert "含まない" in output
    _git(lane["repo"], "merge", "-q", "--ff-only", "lane-branch")
    code, output, saved = _report(lane, capsys, phase="integrated", integrated_head=lane["head"])
    assert (code, saved) == (1, [])
    assert "atk lane integrate" in output
    record = json.loads(lane["record"].read_text())
    lane["record"].write_text(json.dumps({**record, "integration": {"phase": "finalized"}}))
    code, _, saved = _report(lane, capsys, phase="integrated", integrated_head=lane["head"])
    assert code == 0
    assert len(saved) == 1


def _commit(repo: pathlib.Path, branch: str, files: dict[str, str], message: str) -> str:
    _git(repo, "checkout", "-q", branch)
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", *files)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _facts(lane: dict[str, Any], head: str, approved: str) -> m.ReportFacts:
    report = m.LaneReport(lane_id="lane-01", phase="integrated", head=head, summary="統合", integrated_head=head)
    record = json.loads(lane["record"].read_text())
    return lane_report.facts(record, report, approved)


@pytest.fixture
def followed(lane: dict[str, Any]) -> dict[str, Any]:
    """承認HEADの後に統合先が進み、`atk lane integrate`がレーンで統合先を取り込んだ形。  pyfltr: allow-comment"""
    repo = lane["repo"]
    shared = "".join(f"行{n}\n" for n in range(20))
    _commit(repo, "main", {"shared.txt": shared}, "共有ファイル")
    _git(repo, "checkout", "-q", "lane-branch")
    _git(repo, "merge", "-q", "--no-edit", "main")
    approved = _commit(repo, "lane-branch", {"shared.txt": shared.replace("行1\n", "レーン1\n")}, "レーンの変更")
    _commit(repo, "main", {"shared.txt": shared.replace("行18\n", "統合先18\n"), "other.txt": "他\n"}, "他レーン")
    _git(repo, "checkout", "-q", "lane-branch")
    _git(repo, "merge", "-q", "--no-edit", "main")
    return {**lane, "approved": approved, "shared": shared}


def test_a_merge_that_only_takes_in_the_base_branch_follows_the_approved_head(followed: dict[str, Any]) -> None:
    repo, approved = followed["repo"], followed["approved"]
    first = _git(repo, "rev-parse", "HEAD")
    assert (repo / "shared.txt").read_text(encoding="utf-8").count("レーン1") == 1
    assert _facts(followed, first, approved).merged_from == approved
    # 統合先がさらに進み、統合の再開がもう1回取り込んだ形も同じ承認HEADへたどる。  # pyfltr: allow-comment
    _commit(repo, "main", {"more.txt": "追加\n"}, "さらに他レーン")
    _git(repo, "checkout", "-q", "lane-branch")
    _git(repo, "merge", "-q", "--no-edit", "main")
    assert _facts(followed, _git(repo, "rev-parse", "HEAD"), approved).merged_from == approved
    assert _facts(followed, first, first).merged_from is None


def test_a_merge_that_adds_its_own_change_does_not_follow_the_approved_head(followed: dict[str, Any]) -> None:
    repo, approved = followed["repo"], followed["approved"]
    (repo / "calc.py").write_text("def sub(a, b):\n    return b - a\n", encoding="utf-8")
    _git(repo, "commit", "-q", "--amend", "--no-edit", "-a")
    assert _facts(followed, _git(repo, "rev-parse", "HEAD"), approved).merged_from is None


def test_a_conflict_resolution_or_a_merge_of_another_branch_does_not_follow(followed: dict[str, Any]) -> None:
    repo, approved = followed["repo"], followed["approved"]
    _git(repo, "reset", "-q", "--hard", approved)
    _commit(repo, "main", {"shared.txt": followed["shared"].replace("行1\n", "統合先1\n")}, "衝突する変更")
    _git(repo, "checkout", "-q", "lane-branch")
    assert subprocess.run(["git", "-C", str(repo), "merge", "-q", "--no-edit", "main"], check=False).returncode != 0
    (repo / "shared.txt").write_text(followed["shared"].replace("行1\n", "解消1\n"), encoding="utf-8")
    _git(repo, "commit", "-qam", "衝突の解消")
    assert _facts(followed, _git(repo, "rev-parse", "HEAD"), approved).merged_from is None
    _git(repo, "reset", "-q", "--hard", approved)
    _git(repo, "branch", "side", approved)
    _commit(repo, "side", {"side.txt": "別\n"}, "統合先外の変更")
    _git(repo, "checkout", "-q", "lane-branch")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
    assert _facts(followed, _git(repo, "rev-parse", "HEAD"), approved).merged_from is None


def test_scheduler_adopts_a_lane_whose_integration_took_in_the_advanced_base_branch(
    followed: dict[str, Any], tmp_path: pathlib.Path
) -> None:
    """euryaleの試走: 承認HEADへ統合先の追随mergeを足した統合の報告を、採用として閉じる。  pyfltr: allow-comment"""
    repo, approved = followed["repo"], followed["approved"]
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--ff-only", "lane-branch")
    report = m.LaneReport(lane_id="lane-01", phase="integrated", head=head, summary="統合", integrated_head=head)
    reports = followed["record"].parent / "reports"
    reports.mkdir()
    (reports / f"lane-01-{time.time_ns()}-integrated.json").write_text(report.model_dump_json(), encoding="utf-8")
    resources = m.LaneResources(
        record_path=str(followed["record"]), repo_path=str(repo), worktree=str(repo), branch="lane-branch", ready=True
    )
    integrating = m.Lane(
        lane_id="lane-01",
        uid="lane-01-u",
        repo="r",
        wis=("w.md",),
        phase=m.LanePhase.INTEGRATING,
        phase_since=0,
        created_at=0,
        session_id="s-1",
        resources=resources,
        approved_head=approved,
    )
    before = m.LoopState(scheduler_id="x", lanes={"lane-01": integrating})
    store = tmp_path / "store"
    store.mkdir()
    (store / "base.json").write_text(json.dumps({"state": before.model_dump(mode="json"), "keys": {}}), encoding="utf-8")
    scheduler = runner._Runner(store)  # pylint: disable=protected-access
    ((_, body),) = scheduler._reports(integrating)  # pylint: disable=protected-access
    assert body.facts.merged_from == approved
    after = machine.step(before, m.Event(seq=1, at=time.time(), key="k", body=body)).state
    assert after.lanes["lane-01"].closing == "adopted"
