"""CI修正の割当と集約統合が重なる公開を、公開前照合の帰属の境界で確かめる公開CLIの通し試験。

延期とCI修正の単独の照合は`process_flow_deferred_publication_e2e_test.py`にあり、補助は
`agent_toolkit/_testing/process_flow_publication_support.py`を共有する。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _integrated_report as _integrated_report
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_publication_support import _pin as _pin
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)


def _deferred_and_published(flow: _Flow) -> tuple[str, str, dict[str, Any], str, str, pathlib.Path]:
    """前便で延期して公開した2件のAWIを持つレーンを作り、（前提のWI、修正対象のWI、レーン、基点、前提の実装、前便の報告）を返す。

    pyfltr: allow-comment
    """
    repo = str(flow.repo)
    prior, wi = (_add_awi(flow, title) for title in ("prior", "fix"))
    flow.ok("wi", "set-dependencies", wi, "--add", prior, "--target-repo", repo)
    lane = _publication_lane(flow, prior, wi)
    for name in (prior, wi):
        flow.ok("wi", "start-processing", name, "--target-repo", repo)
    flow.ok("wi", "commit")
    first = _implement(flow, lane, prior)
    base = _implement(flow, lane, wi)
    _observation_resume(flow, prior, first)
    _observation_resume(flow, wi, base)
    rows = [{"name": name, "commands": []} for name in (prior, wi)]
    code, _, err = _integrate(flow, lane, base, _manifest(flow, rows, processed_wis=[]))
    assert code == 0, err
    report = _integrated_report(flow, pathlib.Path(lane["record_path"]), lane["lane"], base, wi, base, (prior, first))
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    return prior, wi, lane, base, first, report


def _proof(
    flow: _Flow,
    lane: dict[str, Any],
    wi: str,
    base: str,
    head: str,
    fixes: list[str],
    report: pathlib.Path,
    *,
    start: str | None = None,
    changed: str = "src/fix.py",
) -> str:
    def source(filename: str, text: str) -> str:
        path = flow.tmp / filename
        path.write_text(text, encoding="utf-8")
        return _pin(path)

    proof = {
        "lane": lane["lane"],
        "repository": "github.com/test/repo",
        "ref": "refs/heads/main",
        "base": base,
        "head": head,
        "run": "111",
        "remote": source("remote", f"{base}\trefs/heads/main"),
        "prior": _pin(report),
        "analysis": source("analysis", f"原因分析結果: {base} run 111 job 112 failure 原因{base}\n修正認可根拠: {wi}"),
        "contract": source("contract", f"## 条項1\n\n- 出典: CI記録 111 job 112、{wi}\n"),
        "review": source(
            "review",
            f"状態: completed\nレビュー開始時点: {start or base}\nレビューHEAD: {head}\n未解決の指摘数: 0\n"
            f"条項1: 達成 — 根拠: {changed}:1",
        ),
        "fixes": [{"commit": commit, "cause": base, "jobs": ["112"], "clause": "条項1", "wis": [wi]} for commit in fixes],
    }
    return source("proof.json", json.dumps(proof))


@pytest.mark.cpu_limit(
    5.0, reason="CI修正のレーンが代表として別レーンを集約した公開を正規CLIで作り、修正commitの過不足の照合を確かめる。"
)
def test_ci_fix_lane_aggregating_other_lane_is_published(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    _, wi, lane, base, _, report = _deferred_and_published(flow)
    later = _add_awi(flow, "later")
    member = _publication_lane(flow, later)
    flow.ok("wi", "start-processing", later, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    change = _implement(flow, member, later)
    work = pathlib.Path(lane["worktree"])
    (work / "src" / "fix.py").write_text("VALUE = 2\n", encoding="utf-8")
    git_repository.commit_all(work, "fix: 観測待ちのCI修正")
    fix = git_repository.git_output(work, "rev-parse", "HEAD")
    git_repository.run_git(work, "merge", "--no-ff", "-m", "レーンを集約", change)
    head = git_repository.git_output(work, "rev-parse", "HEAD")
    rows = [{"name": name, "commands": []} for name in json.loads(pathlib.Path(lane["record_path"]).read_text())["wis"]]
    code, _, err = _integrate(flow, lane, head, _manifest(flow, rows, processed_wis=[]), "--restart-review")
    assert code == 0, err
    manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, change)]}], processed_wis=[later])
    code, _, err = _integrate(flow, member, change, manifest, "--no-merge")
    assert code == 0, err
    records = ("--record", lane["record_path"], "--wi", wi, "--record", member["record_path"], "--wi", later)
    code, out, err = _check_publication(
        flow, base, head, *records, "--ci-fix", _proof(flow, lane, wi, base, head, [fix], report)
    )
    assert code == 0, err
    assert json.loads(out)["wis"] == [wi, later]
    for fixes in ([], [fix, change]):
        code, out, err = _check_publication(
            flow, base, head, *records, "--ci-fix", _proof(flow, lane, wi, base, head, fixes, report)
        )
        assert code == 1 and not out and "過不足" in err, err


@pytest.mark.cpu_limit(
    5.0, reason="代表の未公開commitから分岐した参加レーンを集約し、代表の出所不明commitの検出を正規CLIで確かめる。"
)
def test_unattributed_commit_before_participant_branch_is_rejected(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    cause, later = (_add_awi(flow, title) for title in ("採用済み", "参加"))
    lane = _publication_lane(flow, cause)
    flow.ok("wi", "start-processing", cause, "--target-repo", repo)
    flow.ok("wi", "commit")
    adopted = _implement(flow, lane, cause)
    manifest = _manifest(flow, [{"name": cause, "commands": [_adopt(flow, cause, adopted)]}], processed_wis=[cause])
    code, _, err = _integrate(flow, lane, adopted, manifest)
    assert code == 0, err
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", adopted)
    work = pathlib.Path(lane["worktree"])
    git_repository.run_git(work, "commit", "--allow-empty", "--quiet", "-m", "chore: 出所不明")
    (work / "src" / "fix.py").write_text("VALUE = 2\n", encoding="utf-8")
    git_repository.commit_all(work, f"fix: 採用後の修正\n\nWI: {cause}")
    fixed = git_repository.git_output(work, "rev-parse", "HEAD")
    member = _publication_lane(flow, later)
    flow.ok("wi", "start-processing", later, "--target-repo", repo)
    flow.ok("wi", "commit")
    git_repository.run_git(pathlib.Path(member["worktree"]), "reset", "--quiet", "--hard", fixed)
    change = _implement(flow, member, later)
    git_repository.run_git(work, "merge", "--no-ff", "-m", "レーンを集約", change)
    head = git_repository.git_output(work, "rev-parse", "HEAD")
    code, _, err = _integrate(
        flow, lane, head, _manifest(flow, [{"name": cause, "commands": []}], processed_wis=[]), "--restart-review"
    )
    assert code == 0, err
    manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, change)]}], processed_wis=[later])
    code, _, err = _integrate(flow, member, change, manifest, "--no-merge")
    assert code == 0, err
    records = ("--record", lane["record_path"], "--wi", cause, "--record", member["record_path"], "--wi", later)
    code, out, err = _check_publication(flow, adopted, head, *records)
    assert code == 1 and not out and "出所" in err, err


@pytest.mark.cpu_limit(
    6.0, reason="採用した元のレーンとCI修正用の割当が同じWIを扱う公開を正規CLIで作り、1件として照合するかを確かめる。"
)
def test_same_wi_in_original_lane_and_ci_fix_allocation_is_published_once(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    wi = _add_awi(flow, "採用")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    lane = _publication_lane(flow, wi)
    flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    adopted = _implement(flow, lane, wi)
    manifest = _manifest(flow, [{"name": wi, "commands": [_adopt(flow, wi, adopted)]}], processed_wis=[wi])
    code, _, err = _integrate(flow, lane, adopted, manifest)
    assert code == 0, err
    fixer = json.loads(flow.ok("lane", "create", "--repo", repo, "--base-branch", "main", "--lane", "lane-02", "--wi", wi))
    tree = pathlib.Path(fixer["worktree"])
    git_repository.run_git(tree, "merge", "--quiet", "--ff-only", adopted)
    (tree / "src" / "ci.py").write_text("VALUE = 2\n", encoding="utf-8")
    git_repository.commit_all(tree, f"fix: CI修正\n\nWI: {wi}")
    head = git_repository.git_output(tree, "rev-parse", "HEAD")
    code, _, err = _integrate(flow, fixer, head, _manifest(flow, [{"name": wi, "commands": []}], processed_wis=[]))
    assert code == 0, err
    records = ("--record", lane["record_path"], "--record", fixer["record_path"])
    code, out, err = _check_publication(flow, base, head, *records, "--wi", wi)
    assert code == 0, err
    assert json.loads(out)["wis"] == [wi]
    code, out, err = _check_publication(flow, base, head, *records, "--wi", wi, "--wi", wi)
    assert code == 1 and not out, err
    # pyfltr: allow-comment 割当の排他で作れない二重の処置は、所有登録の統合入力を書き換えて再現する。
    owner = pathlib.Path(fixer["record_path"])
    saved = json.loads(owner.read_text(encoding="utf-8"))
    saved["integration"]["input"]["manifest"]["processed_wis"] = [wi]
    owner.write_text(json.dumps(saved), encoding="utf-8")
    code, out, err = _check_publication(flow, base, head, *records, "--wi", wi)
    assert code == 1 and not out and "公開集合と一致しない" in err, err
