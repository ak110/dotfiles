"""延期adoptの統合前のtrailer照合、統合報告の受理、公開前の照合を確かめる公開CLIの通し試験。

補助は`agent_toolkit/_testing/process_flow_publication_support.py`を共有する。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_deferred, lane_integration_steps
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _fix as _fix
from agent_toolkit._testing.process_flow_publication_support import _integrated_report as _integrated_report
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _published as _published
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _advance_target as _advance_target
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest
from agent_toolkit._testing.process_flow_support import _state as _state

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)


def _deferred_lane(flow: _Flow) -> tuple[str, dict[str, Any], pathlib.Path, str]:
    """延期するAWIと未処置のAWIを割り当て、延期するAWIのtrailerを欠いた実装を1件作る。  pyfltr: allow-comment"""
    repo = str(flow.repo)
    deferred, idle = (_add_awi(flow, title) for title in ("延期", "未処置"))
    lane = _publication_lane(flow, deferred, idle)
    flow.ok("wi", "start-processing", deferred, "--target-repo", repo)
    flow.ok("wi", "commit")
    worktree = pathlib.Path(lane["worktree"])
    (worktree / "src" / "deferred.py").write_text("VALUE = 1\n", encoding="utf-8")
    git_repository.commit_all(worktree, "feat: 延期する実装")
    manifest = _manifest(flow, [{"name": deferred, "commands": []}, {"name": idle, "commands": []}], processed_wis=[])
    return deferred, lane, manifest, git_repository.git_output(worktree, "rev-parse", "HEAD")


def _add_trailer(lane: dict[str, Any], wi: str) -> str:
    worktree = pathlib.Path(lane["worktree"])
    git_repository.run_git(worktree, "commit", "--allow-empty", "--quiet", "-m", f"fix: 延期の対応付け\n\nWI: {wi}")
    return git_repository.git_output(worktree, "rev-parse", "HEAD")


@pytest.mark.parametrize("check_only", [True, False], ids=["check-only", "integrate"])
@pytest.mark.cpu_limit(3.0, reason="正規CLIで延期AWIの観測再開記録を保存し、統合前のtrailer照合を正負で対照する。")
def test_integration_requires_trailer_of_deferred_wi(flow: _Flow, check_only: bool) -> None:
    deferred, lane, manifest, reviewed = _deferred_lane(flow)
    _observation_resume(flow, deferred, reviewed)
    target = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    extra = ("--check-only",) if check_only else ()
    code, _, err = _integrate(flow, lane, reviewed, manifest, *extra)
    assert code == 2 and "WI: trailerが無い" in err and deferred in err and "--reviewed-head" in err, err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target
    fixed = _add_trailer(lane, deferred)
    code, result, err = _integrate(flow, lane, fixed, manifest, *extra)
    assert code == 0, err
    assert result.get("passed") if check_only else result["integrated_head"] == fixed


@pytest.mark.parametrize("stale", ["reimplement", "other-commit"])
@pytest.mark.cpu_limit(
    3.0, reason="正規CLIで延期AWIの再開記録が未更新の統合報告の拒否と、更新後の受理・公開前照合の通過を対照する。"
)
def test_integrated_report_requires_resume_record_of_deferred_wi(flow: _Flow, stale: str) -> None:
    deferred, lane, manifest, _ = _deferred_lane(flow)
    fixed = _add_trailer(lane, deferred)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    _observation_resume(flow, deferred, fixed)
    code, integrated, err = _integrate(flow, lane, fixed, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    head = integrated["integrated_head"]
    owner = pathlib.Path(lane["record_path"])
    if stale == "reimplement":
        _observation_resume(flow, deferred, fixed, mode="再実装へ戻す")
    else:
        _observation_resume(flow, deferred, "a" * 40)
    payload = {
        "lane_id": lane["lane"],
        "phase": "integrated",
        "head": head,
        "integrated_head": head,
        "summary": "観測の再開を残す",
        "outcome": {
            "plans": [],
            "adopted": [],
            "rejected": [],
            "deferred": [{"awi": deferred, "commit": fixed}],
            "agent_docs": [],
            "agent_docs_total": [],
        },
    }
    source = flow.tmp / "stale-integrated.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    reports = owner.parent / "reports"
    for extra in ((), ("--force", "--reason", "手動統合の対照")):
        code, out, err = flow.atk("lane", "report", "--record", str(owner), "--file", str(source), *extra)
        assert code == 1 and not out, (out, err)
        assert deferred in err and "atk wi edit" in err and "反映後の観測だけが残る" in err, err
        assert not reports.is_dir() or not list(reports.glob("*.json"))
    _observation_resume(flow, deferred, fixed)
    _integrated_report(flow, owner, lane["lane"], head, deferred, fixed)
    assert _published(flow, base, head) == {deferred: "observation"}


@pytest.mark.cpu_limit(
    5.0,
    reason="採用・公開済みWIのCI修正がCI失敗のAWIも示す時、着手前の統合を拒否し、着手して延期として統合すれば"
    "公開前の照合を通ることを正規CLIで確かめる。",
)
def test_ci_failure_awi_is_started_and_deferred_before_integration(flow: _Flow) -> None:
    cause, failure = (_add_awi(flow, title) for title in ("CIで失敗した採用済み", "CI失敗"))
    lane = _publication_lane(flow, cause)
    _start(flow, cause)
    base = _implement(flow, lane, cause)
    _finalize(flow, lane, base, [{"name": cause, "commands": [_adopt(flow, cause, base)]}])
    _track(flow)
    fixed = _fix(lane, cause, failure)
    manifest = _manifest(flow, [{"name": cause, "commands": []}], processed_wis=[])
    code, _, err = _integrate(flow, lane, fixed, manifest, "--check-only")
    assert code == 2 and f"- {failure}（状態 inbox）: {fixed}" in err and f"- {cause}" not in err, err
    assert "start-processing" in err and "atk lane create" in err, err

    _start(flow, failure)
    _publication_lane(flow, cause, failure)
    _observation_resume(flow, failure, fixed)
    _finalize(flow, lane, fixed, [{"name": cause, "commands": []}, {"name": failure, "commands": []}])
    assert _published(flow, base, fixed) == {cause: "adopted", failure: "observation"}


@pytest.mark.parametrize("state", ["processing", "inbox"])
@pytest.mark.cpu_limit(4.0, reason="延期と採用を1つの統合で最終化し、再開記録の有無と再開区分の違いで公開前の照合を対照する。")
def test_publication_reads_latest_resume_record_of_deferred_wi(flow: _Flow, state: str) -> None:
    deferred, regular = (_add_awi(flow, title) for title in ("延期", "採用"))
    base = _track(flow)
    lane = _publication_lane(flow, deferred, regular)
    _start(flow, deferred, regular)
    implemented = _implement(flow, lane, deferred)
    head = _implement(flow, lane, regular)
    _observation_resume(flow, deferred, implemented)
    _finalize(
        flow, lane, head, [{"name": deferred, "commands": []}, {"name": regular, "commands": [_adopt(flow, regular, head)]}]
    )
    if state == "inbox":
        flow.ok("wi", "return-to-inbox", deferred, "--target-repo", str(flow.repo))
    assert _published(flow, base, head) == {deferred: "observation", regular: "adopted"}
    _observation_resume(flow, deferred, implemented, mode="再実装へ戻す")
    code, out, err = _check_publication(flow, base, head)
    assert code == 1 and not out and f"- {deferred}（状態 {state}）: {implemented}" in err, err


@pytest.mark.cpu_limit(3.0, reason="観測の再開記録を残して採用したAWIを、修正だけで再統合する統合前照合を正規CLIで確かめる。")
def test_adopted_wi_with_resume_record_is_not_a_deferred_candidate(flow: _Flow) -> None:
    deferred, lane, initial, reviewed = _deferred_lane(flow)
    idle = [row for row in json.loads(initial.read_text(encoding="utf-8"))["wis"] if row["name"] != deferred]
    fixed = _add_trailer(lane, deferred)
    _observation_resume(flow, deferred, fixed)
    rows = [{"name": deferred, "commands": [_adopt(flow, deferred, fixed)]}, *idle]
    code, result, err = _integrate(flow, lane, fixed, _manifest(flow, rows, processed_wis=[deferred]))
    assert code == 0 and result["phase"] == "finalized", err
    assert reviewed != fixed
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", result["integrated_head"])
    worktree = pathlib.Path(lane["worktree"])
    git_repository.run_git(worktree, "commit", "--allow-empty", "--quiet", "-m", f"fix: 採用後の修正\n\nWI: {deferred}")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    manifest = _manifest(flow, [{"name": deferred, "commands": []}, *idle], processed_wis=[])
    code, checked, err = _integrate(flow, lane, head, manifest, "--restart-review", "--check-only")
    assert code == 0 and checked["passed"], err


@pytest.mark.cpu_limit(3.0, reason="実装が統合先に入った後にinboxへ戻したAWIを割当に残し、次の統合前照合を正規CLIで確かめる。")
def test_inbox_wi_whose_resume_commit_is_in_target_is_not_a_deferred_candidate(flow: _Flow) -> None:
    deferred, lane, initial, _ = _deferred_lane(flow)
    idle = [row for row in json.loads(initial.read_text(encoding="utf-8"))["wis"] if row["name"] != deferred]
    fixed = _add_trailer(lane, deferred)
    _observation_resume(flow, deferred, fixed)
    rows = [{"name": deferred, "commands": [_adopt(flow, deferred, fixed)]}, *idle]
    code, result, err = _integrate(flow, lane, fixed, _manifest(flow, rows, processed_wis=[deferred]))
    assert code == 0 and result["phase"] == "finalized", err
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", result["integrated_head"])
    # pyfltr: allow-comment 冷却待ちでinboxへ戻した実装済みのWIと同じ形にする（観測の再開記録の実装commitは公開済み）。
    flow.ok("wi", "return-to-inbox", "--state", "adopted", deferred, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    worktree = pathlib.Path(lane["worktree"])
    git_repository.run_git(worktree, "commit", "--allow-empty", "--quiet", "-m", "fix: 別の修正")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    manifest = _manifest(flow, [{"name": deferred, "commands": []}, *idle], processed_wis=[])
    code, checked, err = _integrate(flow, lane, head, manifest, "--restart-review", "--check-only")
    assert code == 0 and checked["passed"], err


@pytest.mark.cpu_limit(3.0, reason="統合範囲に実装を持つinboxの延期候補を割当に置き、統合前照合の拒否を正規CLIで確かめる。")
def test_inbox_wi_whose_resume_commit_is_in_integration_range_is_rejected(flow: _Flow) -> None:
    deferred, idle = (_add_awi(flow, title) for title in ("延期", "未処置"))
    lane = _publication_lane(flow, deferred, idle)
    flow.ok("wi", "return-to-inbox", deferred, "--target-repo", str(flow.repo))
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    head = _implement(flow, lane, deferred)
    _observation_resume(flow, deferred, head)
    manifest = _manifest(flow, [{"name": deferred, "commands": []}, {"name": idle, "commands": []}], processed_wis=[])
    for extra in (("--check-only",), ()):
        code, _, err = _integrate(flow, lane, head, manifest, *extra)
        assert code == 2 and deferred in err and "processingでない" in err and "start-processing" in err, err


@pytest.mark.parametrize("record", ["missing", "published"])
@pytest.mark.cpu_limit(
    4.0,
    reason="延期の再開記録が無いか公開済みのcommitを指す統合を、統合前と報告の受理で同じ理由で拒否するかを正規CLIで確かめる。",
)
def test_integration_requires_resume_record_before_integrated_report(flow: _Flow, record: str) -> None:
    deferred, lane, manifest, _ = _deferred_lane(flow)
    if record == "missing":
        # pyfltr: allow-comment 再開記録の無い延期WIは、処置済みWIに入れたときだけ処理を続けるWIと区別できる。
        manifest = _manifest(flow, json.loads(manifest.read_text(encoding="utf-8"))["wis"], processed_wis=[deferred])
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    fixed = _add_trailer(lane, deferred)
    if record == "published":
        _observation_resume(flow, deferred, base)
    for extra in (("--check-only",), ()):
        code, _, err = _integrate(flow, lane, fixed, manifest, *extra)
        assert code == 2 and deferred in err, err
        assert lane_deferred.DEFERRED_PROBLEMS_REASON in err and lane_deferred.DEFERRED_PROBLEMS_NEXT_ACTION in err, err
    _observation_resume(flow, deferred, fixed)
    code, checked, err = _integrate(flow, lane, fixed, manifest, "--check-only")
    assert code == 0 and checked["passed"] and "warnings" not in checked, err
    code, integrated, err = _integrate(flow, lane, fixed, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    owner = pathlib.Path(lane["record_path"])
    _integrated_report(flow, owner, lane["lane"], integrated["integrated_head"], deferred, fixed)


@pytest.mark.cpu_limit(
    4.0,
    reason="部分統合の後も処理を続けるWIの実装commitを統合範囲に置き、延期と別の理由で拒否し、外せば通ることを正規CLIで確かめる。",
)
def test_partial_integration_rejects_continuing_wi_commit_apart_from_deferred(flow: _Flow) -> None:
    repo = str(flow.repo)
    continuing, regular = (_add_awi(flow, title) for title in ("継続", "採用"))
    lane = _publication_lane(flow, continuing, regular)
    for wi in (continuing, regular):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    worktree = pathlib.Path(lane["worktree"])
    start = git_repository.git_output(worktree, "rev-parse", "HEAD")
    _implement(flow, lane, continuing)
    reviewed = _implement(flow, lane, regular)
    rows = [{"name": continuing, "commands": []}, {"name": regular, "commands": [_adopt(flow, regular, reviewed)]}]
    manifest = _manifest(flow, rows, processed_wis=[regular])
    target = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    for extra in (("--check-only",), ()):
        code, _, err = _integrate(flow, lane, reviewed, manifest, *extra)
        assert code == 2 and continuing in err and regular not in err, err
        assert lane_deferred.CONTINUING_PROBLEMS_REASON in err and lane_deferred.CONTINUING_PROBLEMS_NEXT_ACTION in err, err
        assert lane_deferred.DEFERRED_PROBLEMS_REASON not in err, err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target
    # pyfltr: allow-comment 処理を続けるWIのcommitを統合範囲から外せば、処置済みWIだけで統合できる。
    git_repository.run_git(worktree, "reset", "--hard", "--quiet", start)
    reviewed = _implement(flow, lane, regular)
    rows[1]["commands"] = [_adopt(flow, regular, reviewed)]
    code, integrated, err = _integrate(flow, lane, reviewed, _manifest(flow, rows, processed_wis=[regular]))
    assert code == 0 and integrated["phase"] == "finalized", err
    assert _state(flow, continuing) == "processing"


@pytest.mark.parametrize("commits", [0, 2], ids=["no-commit-line", "two-commit-lines"])
@pytest.mark.cpu_limit(
    3.0,
    reason="実装commitの行が不正な延期の再開記録を処置済みWIの外に置き、延期の不一致として記録の内容を示すかを正規CLIで確かめる。",
)
def test_malformed_observation_record_is_reported_as_deferred_mismatch(flow: _Flow, commits: int) -> None:
    deferred, lane, manifest, _ = _deferred_lane(flow)
    fixed = _add_trailer(lane, deferred)
    draft = flow.tmp / "malformed-resume.md"
    draft.write_text(
        "## 反映後の観測の再開記録\n\n- 再開区分: 反映後の観測だけが残る\n"
        + "".join(f"- 実装commit: {fixed}\n" for _ in range(commits))
        + "- 確認期限: 2099-01-01T00:00:00+09:00\n",
        encoding="utf-8",
    )
    flow.ok("wi", "edit", deferred, "--append", "--body-file", str(draft), "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    code, _, err = _integrate(flow, lane, fixed, manifest, "--check-only")
    assert code == 2 and deferred in err and lane_deferred.DEFERRED_PROBLEMS_REASON in err, err
    assert "再開区分「- 再開区分: 反映後の観測だけが残る」" in err, err
    assert lane_deferred.CONTINUING_PROBLEMS_REASON not in err, err


@pytest.mark.parametrize("no_merge", [False, True], ids=["merge", "no-merge"])
@pytest.mark.cpu_limit(5.0, reason="延期・途中成果・差し戻しを1つの統合で最終化し、記録の追記が延期の更新を妨げないかを見る。")
def test_partial_records_do_not_skip_deferred_metadata(flow: _Flow, no_merge: bool) -> None:
    deferred, partial, returned = (_add_awi(flow, title) for title in ("延期", "継続", "差し戻し"))
    base = _track(flow)
    lane = _publication_lane(flow, deferred, partial, returned)
    _start(flow, deferred, partial, returned)
    implemented = _implement(flow, lane, deferred)
    _implement(flow, lane, partial)
    head = _implement(flow, lane, returned)
    git_repository.run_git(flow.repo, "branch", "fix/deferred", implemented)
    entry = wi_entry_files.entry_path(flow.notes, deferred)
    text = entry.read_text(encoding="utf-8").replace("---\n", "---\nmerge_branch: fix/deferred\n", 1)
    entry.write_text(text, encoding="utf-8")
    _observation_resume(flow, deferred, implemented, earliest="2099-01-01T00:00:00+09:00")
    if no_merge:
        git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", head)
    rows = [
        {"name": deferred, "commands": []},
        {"name": partial, "commands": [], "partial_continue": True},
        {
            "name": returned,
            "commands": [lane_integration_steps.atk_script("wi", "return-to-inbox", returned, "--target-repo", str(flow.repo))],
        },
    ]
    _finalize(flow, lane, head, rows, *(("--no-merge",) if no_merge else ()))
    saved = json.loads(pathlib.Path(lane["record_path"]).read_text(encoding="utf-8"))["integration"]
    assert saved["results"]["deferred-observation-metadata"]["removed_merge_branches"] == {deferred: "fix/deferred"}
    text = entry.read_text(encoding="utf-8")
    assert "merge_branch:" not in text and "cooldown_until: '2099-01-01T00:00:00+09:00'" in text
    assert not partial_record.heads(text)
    for wi in (partial, returned):
        assert partial_record.heads(wi_entry_files.entry_path(flow.notes, wi).read_text(encoding="utf-8")) == {head}
    assert _published(flow, base, head) == {deferred: "observation", partial: "partial", returned: "partial"}
