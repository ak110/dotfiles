"""延期adoptとCI修正の再統合を公開前に照合し、統合前のtrailer照合と統合報告の受理を確かめる公開CLIの通し試験。

部分統合・集約統合は`process_flow_publication_e2e_test.py`にあり、補助は`agent_toolkit/_testing/process_flow_publication_support.py`を共有する。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_deferred, lane_report
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _integrated_report as _integrated_report
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_publication_support import _pin as _pin
from agent_toolkit._testing.process_flow_publication_support import _publication_args as _publication_args
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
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


@pytest.mark.parametrize("mixed", [False, True], ids=["deferred-only", "mixed"])
@pytest.mark.cpu_limit(4.0, reason="正規CLIで延期の統合と報告、次の通常統合、公開前照合までを対照する。")
def test_publication_checks_deferred_adopt_without_selection(flow: _Flow, monkeypatch: pytest.MonkeyPatch, mixed: bool) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    deferred, regular, idle, correction = (_add_awi(flow, title) for title in ("延期", "採用", "未処置", "後続の修正"))
    lane = _publication_lane(flow, deferred, regular, idle)
    for wi in (deferred, regular) if mixed else (deferred,):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    implemented = reviewed = _implement(flow, lane, deferred)
    processed = []
    if mixed:
        reviewed = _implement(flow, lane, regular)
        processed = [_adopt(flow, regular, reviewed)]
    _advance_target(flow)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    manifest = _manifest(
        flow,
        [{"name": deferred, "commands": []}, {"name": regular, "commands": processed}, {"name": idle, "commands": []}],
        processed_wis=[regular] if mixed else [],
    )
    owner = pathlib.Path(lane["record_path"])
    names = [regular, deferred] if mixed else [deferred]
    args = ("--record", str(owner), *[arg for name in names for arg in ("--wi", name)])
    assert _check_publication(flow, base, reviewed, *args)[0] == 1
    _observation_resume(flow, deferred, implemented)
    code, integrated, err = _integrate(flow, lane, reviewed, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    head = integrated["integrated_head"]
    assert reviewed != head
    assert not git_repository.git_output(flow.repo, "show", "-s", "--format=%(trailers:key=WI,valueonly)", head)
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 1 and not out and "当回の統合報告と対象AWIの最新の観測再開記録" in err
    assert "選定原本のある割当はpick-wi-check" in err
    report = _integrated_report(flow, owner, lane["lane"], head, deferred, implemented)

    paths = (owner, report, wi_entry_files.entry_path(flow.notes, deferred, state="processing"))
    snapshot = [path.read_bytes() for path in paths]
    notes = git_repository.git_output(flow.notes, "show-ref")
    refs = git_repository.git_output(flow.repo, "show-ref")
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 0, err
    assert json.loads(out)["wis"] == names and json.loads(out)["candidate"] == head
    code, _, err = flow.atk(
        "lane", "create", "--repo", repo, "--base-branch", "main", "--lane", lane["lane"], "--wi", regular, "--wi", idle
    )
    assert code == 2 and head in err
    assert _check_publication(flow, base, head, *args)[0] == 0
    assert [path.read_bytes() for path in paths] == snapshot
    assert git_repository.git_output(flow.notes, "show-ref") == notes
    assert git_repository.git_output(flow.repo, "show-ref") == refs
    assert _check_publication(flow, base, head, *args, "--wi", idle)[0] == 1

    if mixed:
        return

    later = _publication_lane(flow, correction)
    flow.ok("wi", "start-processing", correction, "--target-repo", repo)
    flow.ok("wi", "commit")
    candidate = _implement(flow, later, correction)
    manifest = _manifest(flow, [{"name": correction, "commands": [_adopt(flow, correction, candidate)]}])
    code, integrated, err = _integrate(flow, later, candidate, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    later_args = ("--record", later["record_path"], "--wi", correction)
    assert _check_publication(flow, base, candidate, *later_args)[0] == 1
    argv = _publication_args(flow, base, candidate, *args, *later_args)
    launcher = pathlib.Path(__file__).parents[1] / "atk.py"
    run = subprocess.run([sys.executable, str(launcher), *argv], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["wis"] == [deferred, correction]
    assert json.loads(run.stdout)["candidate"] == candidate
    assert [path.read_bytes() for path in paths] == snapshot
    saved = json.loads(snapshot[0])
    data = json.loads(snapshot[1])
    for path, bad, expected in (
        (owner, {**saved, "integration": {**saved["integration"], "phase": "verified"}}, "最終化されていない"),
        (owner, {**saved, "integration": {**saved["integration"], "integrated_head": candidate}}, "公開対象"),
        (owner, {**saved, "wis": [idle]}, "帰属しない"),
        (report, {**data, "lane_id": later["lane"]}, "統合報告"),
        (report, {**data, "integrated_head": candidate}, "公開対象"),
        (report, {**data, "outcome": {**data["outcome"], "deferred": [{"awi": deferred, "commit": candidate}]}}, "帰属しない"),
    ):
        original = path.read_bytes()
        path.write_text(json.dumps(bad), encoding="utf-8")
        code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
        assert code == 1 and not out and expected in err, (expected, err)
        path.write_bytes(original)

    def change_report(value: lane_report.LaneReport) -> list[str]:
        report.write_text(json.dumps({**data, "summary": "更新"}), encoding="utf-8")
        return original_fields(value)

    def change_notes(value: lane_report.LaneReport) -> list[str]:
        git_repository.run_git(flow.notes, "commit", "--allow-empty", "-m", "照合中にnotesを進める")
        return original_fields(value)

    original_fields = lane_report.field_problems
    for change, diagnostic in ((change_report, "統合報告が変わった"), (change_notes, "private-notesの先端が変わった")):
        with monkeypatch.context() as patch:
            patch.setattr(lane_report, "field_problems", change)
            code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
            assert code == 1 and not out and diagnostic in err
            assert "記録やrefが変わったら入力を取り直す" in err
        report.write_bytes(snapshot[1])
    flow.ok("wi", "commit")

    for replacement in ("a" * 40, candidate):
        _observation_resume(flow, deferred, replacement)
        code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
        assert code == 1 and not out and "最新の観測再開記録" in err
    _observation_resume(flow, deferred, implemented, mode="再実装へ戻す")
    code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
    assert code == 1 and not out and "最新の観測再開記録" in err
    _observation_resume(flow, deferred, implemented)
    flow.ok("wi", "adopt", deferred, "--commit", head, "--target-repo", repo)
    flow.ok("wi", "commit")
    code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
    assert code == 1 and not out and "最新の観測再開記録" in err


@pytest.mark.parametrize("extra", ["", "unknown", "missing", "mixed"])
@pytest.mark.cpu_limit(4.0, reason="採用・公開済みの同じAWIを再統合し、修正単独と通常の統合を重ねた候補を照合する。")
def test_publication_checks_ci_fix(flow: _Flow, monkeypatch: pytest.MonkeyPatch, extra: str) -> None:
    allow_lanes(monkeypatch, 2)
    wi, idle, later = (_add_awi(flow, title) for title in ("既採用", "未処置", "次の通常処置"))
    lane = _publication_lane(flow, wi, idle)
    flow.ok("wi", "start-processing", wi, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    base = _implement(flow, lane, wi)
    rows = [{"name": wi, "commands": []}, {"name": idle, "commands": []}]
    initial = [{"name": wi, "commands": [_adopt(flow, wi, base)]}, rows[1]]
    code, result, err = _integrate(flow, lane, base, _manifest(flow, initial, processed_wis=[wi]))
    assert code == 0 and result["phase"] == "finalized", err
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    work = pathlib.Path(lane["worktree"])
    if extra in {"missing", "mixed"}:
        git_repository.run_git(work, "commit", "--allow-empty", "-m", "fix: 出所不明")
    if extra != "missing":
        name = "20261201-000000-099.md" if extra == "unknown" else wi
        git_repository.run_git(work, "commit", "--allow-empty", "-m", f"fix: CI修正\n\nWI: {name}")
    head = git_repository.git_output(work, "rev-parse", "HEAD")
    manifest = _manifest(flow, rows, processed_wis=[])
    code, result, err = _integrate(flow, lane, head, manifest, "--restart-review")
    assert code == 0 and result["phase"] == "finalized", err
    owner = pathlib.Path(lane["record_path"])
    args = ("--record", str(owner), "--wi", wi)
    paths = (owner, wi_entry_files.entry_path(flow.notes, wi, state="adopted"))
    snapshot = [path.read_bytes() for path in paths]
    refs = [git_repository.git_output(repo, "show-ref") for repo in (flow.repo, flow.notes)]
    code, out, err = _check_publication(flow, base, head, *args)
    assert [path.read_bytes() for path in paths] == snapshot
    assert [git_repository.git_output(repo, "show-ref") for repo in (flow.repo, flow.notes)] == refs
    if extra:
        assert code == 1 and not out, (out, err)
        return
    assert code == 0, err
    data = json.loads(out)
    assert (data["base"], data["candidate"], data["wis"]) == (base, head, [wi])
    saved = json.loads(snapshot[0])
    state = saved["integration"]
    inputs = state["input"]
    incomplete = {**inputs, "manifest": {**inputs["manifest"], "wis": rows[1:]}}
    for change in (
        {"wis": [idle]},
        {"integration": {**state, "input": incomplete}},
        {"integration": {**state, "phase": "verified"}},
        {"integration": {**state, "input": {**inputs, "branch": "other"}}},
    ):
        owner.write_text(json.dumps({**saved, **change}), encoding="utf-8")
        code, out, err = _check_publication(flow, base, head, *args)
        assert code == 1 and not out, (out, err)
    owner.write_bytes(snapshot[0])

    second = _publication_lane(flow, later)
    flow.ok("wi", "start-processing", later, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    candidate = _implement(flow, second, later)
    manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, candidate)]}])
    code, result, err = _integrate(flow, second, candidate, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    both = (*args, "--record", second["record_path"], "--wi", later)
    launcher = pathlib.Path(__file__).parents[1] / "atk.py"
    argv = _publication_args(flow, base, candidate, *both)
    run = subprocess.run([sys.executable, str(launcher), *argv], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    data = json.loads(run.stdout)
    assert (data["base"], data["candidate"], data["wis"]) == (base, candidate, [wi, later])
    assert [path.read_bytes() for path in paths] == snapshot
    original = snapshot[1].decode()
    missing = "20261201-000000-099.md"
    paths[1].write_text(original.replace("state: adopted", f"state: adopted\ndepends_on: [{missing}]"), encoding="utf-8")
    git_repository.run_git(flow.notes, "commit", "-am", "先行欠落の対照")
    code, out, err = _check_publication(flow, base, candidate, *both)
    assert code == 1 and not out and missing in err, err
    line = next(line for line in original.splitlines() if line.startswith("- 対応commit: "))
    for replacement in ("", f"- 対応commit: {head}", f"{line}\n- 対応commit: {candidate}"):
        paths[1].write_text(original.replace(line, replacement), encoding="utf-8")
        git_repository.run_git(flow.notes, "commit", "-am", "採用記録の対照")
        code, out, err = _check_publication(flow, base, candidate, *both)
        assert code == 1 and not out, (out, err)


@pytest.mark.parametrize("order", ["later", "earlier", "overlap"])
@pytest.mark.cpu_limit(5.0, reason="前便の延期とCI修正の再統合を公開CLIで作り、証拠の差し替えと別レーンの統合を照合する。")
def test_publication_checks_deferred_ci_fix(flow: _Flow, monkeypatch: pytest.MonkeyPatch, order: str) -> None:
    allow_lanes(monkeypatch, 2)
    prior, wi, later = (_add_awi(flow, title) for title in ("prior", "fix", "later"))
    repo = str(flow.repo)
    flow.ok("wi", "set-dependencies", wi, "--add", prior, "--target-repo", repo)
    lane = _publication_lane(flow, prior, wi)
    other = _publication_lane(flow, later) if order != "later" else None
    for name in (prior, wi):
        flow.ok("wi", "start-processing", name, "--target-repo", repo)
    flow.ok("wi", "commit")
    first = _implement(flow, lane, prior)
    base = _implement(flow, lane, wi)
    rows = [{"name": name, "commands": []} for name in (prior, wi)]
    _observation_resume(flow, prior, first)
    _observation_resume(flow, wi, base)
    code, _, err = _integrate(flow, lane, base, _manifest(flow, rows, processed_wis=[]))
    assert code == 0, err
    owner = pathlib.Path(lane["record_path"])
    report = _integrated_report(flow, owner, lane["lane"], base, wi, base, (prior, first))
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    work = pathlib.Path(lane["worktree"])
    start = base
    if other:
        flow.ok("wi", "start-processing", later, "--target-repo", repo)
        flow.ok("wi", "commit")
        change = _implement(flow, other, later)
        tree = pathlib.Path(other["worktree"])
        git_repository.run_git(tree, "merge", "--no-ff", "-m", "CI入力を第2親にする", base)
        if order == "overlap":
            (tree / "src/fix.py").write_text("VALUE = 3\n", encoding="utf-8")
            git_repository.commit_all(tree, f"feat: 同じファイルを変更\n\nWI: {later}")
        start = git_repository.git_output(tree, "rev-parse", "HEAD")
        manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, change)]}])
        code, _, err = _integrate(flow, other, start, manifest)
        assert code == 0, err
        git_repository.run_git(work, "merge", "--ff-only", start)
    (work / "src/fix.py").write_text("VALUE = 2\n", encoding="utf-8")
    git_repository.commit_all(work, "fix: 観測待ちのCI修正")
    head = git_repository.git_output(work, "rev-parse", "HEAD")
    code, _, err = _integrate(flow, lane, head, _manifest(flow, rows, processed_wis=[]), "--restart-review")
    assert code == 0, err

    def source(filename: str, text: str) -> str:
        path = flow.tmp / filename
        path.write_text(text, encoding="utf-8")
        return _pin(path)

    fix = {"commit": head, "cause": base, "jobs": ["112"], "clause": "条項1", "wis": [wi]}
    proof = {
        "lane": lane["lane"],
        "repository": "github.com/test/repo",
        "ref": "refs/heads/main",
        "base": base,
        "head": head,
        "run": "111",
        "remote": source("remote", f"{base}\trefs/heads/main"),
        "prior": _pin(report),
        "analysis": source("analysis", f"原因分析結果: {base} run 111 job 112 113 114 failure 原因{base}\n修正認可根拠: {wi}"),
        "contract": source("contract", f"## 条項1\n\n- 出典: CI記録 111 job 112、{wi}\n"),
        "review": source(
            "review",
            f"状態: completed\nレビュー開始時点: {start}\nレビューHEAD: {head}\n未解決の指摘数: 0\n"
            "条項1: 達成 — 根拠: src/fix.py:1",
        ),
        "fixes": [fix],
    }
    args = ("--record", str(owner), "--wi", wi)
    assert _check_publication(flow, base, head, *args)[0] == 1
    if other:
        extra = ("--record", other["record_path"], "--wi", later)
        pinned = ("--ci-fix", source("proof.json", json.dumps(proof)))
        code, out, err = _check_publication(flow, base, head, *args, *extra, *pinned)
        if order == "overlap":
            assert code == 1 and not out and "src/fix.py" in err, err
            return
        assert code == 0, err
        assert (json.loads(out)["candidate"], json.loads(out)["wis"]) == (head, [wi, later])
        assert _check_publication(flow, base, head, *extra, *args, *pinned)[0] == 0
        code, out, err = _check_publication(flow, base, head, *args, *pinned)
        assert code == 1 and not out and start in err, err
        review = (flow.tmp / "review").read_text(encoding="utf-8").replace(start, head)
        proof["review"] = source("review", review)
        bad = source("proof.json", json.dumps(proof))
        code, out, err = _check_publication(flow, base, head, *args, *extra, "--ci-fix", bad)
        assert code == 1 and not out and "レビュー" in err, err
        return
    for change in (
        {"fixes": []},
        {"fixes": [{**fix, "jobs": ["999"]}]},
        {"fixes": [{**fix, "jobs": []}]},
        {"fixes": [{**fix, "wis": [prior]}]},
        {"fixes": [{**fix, "commit": first}]},
        {"head": base},
        {"base": first},
        {"analysis": proof["contract"]},
        {"review": proof["analysis"]},
    ):
        bad = source("proof.json", json.dumps({**proof, **change}))
        code, out, err = _check_publication(flow, base, head, *args, "--ci-fix", bad)
        assert code == 1 and not out, err
    args = (*args, "--ci-fix", source("proof.json", json.dumps(proof)))
    paths = [owner, report, *(wi_entry_files.entry_path(flow.notes, name, state="processing") for name in (prior, wi))]
    snapshot = [p.read_bytes() for p in paths]
    refs = [git_repository.git_output(tree, "show-ref") for tree in (flow.repo, flow.notes)]
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 0, err
    data = json.loads(out)
    assert (data["candidate"], data["wis"], data["prerequisites"]) == (head, [wi], [prior])
    assert snapshot == [p.read_bytes() for p in paths]
    assert refs == [git_repository.git_output(tree, "show-ref") for tree in (flow.repo, flow.notes)]
    second = _publication_lane(flow, later)
    flow.ok("wi", "start-processing", later, "--target-repo", repo)
    flow.ok("wi", "commit")
    candidate = _implement(flow, second, later)
    manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, candidate)]}])
    assert _integrate(flow, second, candidate, manifest)[0] == 0
    assert _check_publication(flow, base, candidate, *args)[0] == 1
    both = (*args, "--record", second["record_path"], "--wi", later)
    code, out, err = _check_publication(flow, base, candidate, *both)
    assert code == 0 and json.loads(out)["wis"] == [wi, later], err
    for name, original in ((prior, first), (wi, base)):
        _observation_resume(flow, name, candidate)
        code, out, err = _check_publication(flow, base, candidate, *both)
        assert code == 1 and not out and name in err, err
        _observation_resume(flow, name, original)
    _observation_resume(flow, wi, base, mode="再実装へ戻す")
    assert _check_publication(flow, base, candidate, *both)[0] == 1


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


@pytest.mark.parametrize("case", ["append", "target-advanced", "not-descendant", "advanced-on-retry"])
@pytest.mark.cpu_limit(4.0, reason="未送信の最終化へ補正commitを追加統合し、公開前照合と拒否の組み合わせを正規CLIで対照する。")
def test_integration_appends_to_unsent_finalized_lane(flow: _Flow, case: str) -> None:
    deferred, lane, manifest, reviewed = _deferred_lane(flow)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    code, integrated, err = _integrate(flow, lane, reviewed, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    head = integrated["integrated_head"]
    owner = pathlib.Path(lane["record_path"])
    _observation_resume(flow, deferred, head)
    _integrated_report(flow, owner, lane["lane"], head, deferred, head)
    args = ("--record", str(owner), "--wi", deferred)
    code, _, err = _check_publication(flow, base, head, *args)
    assert code == 1 and "帰属しない" in err, err

    if case == "target-advanced":
        _advance_target(flow)
    if case == "not-descendant":
        git_repository.run_git(pathlib.Path(lane["worktree"]), "reset", "--quiet", "--hard", f"{head}^")
    fixed = _add_trailer(lane, deferred)
    if case in {"target-advanced", "not-descendant"}:
        target = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
        for extra in (("--check-only",), ()):
            code, _, err = _integrate(flow, lane, fixed, manifest, *extra)
            assert code == 2 and "送信を確認できない" in err and head in err, err
        assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target
        assert json.loads(owner.read_text(encoding="utf-8"))["integration"]["integrated_head"] == head
        return
    if case == "advanced-on-retry":
        failing = json.loads(manifest.read_text(encoding="utf-8"))
        passing = failing["verification"]
        failing["verification"] = [[sys.executable, "-c", "raise SystemExit(3)"]]
        manifest.write_text(json.dumps(failing), encoding="utf-8")
        code, _, err = _integrate(flow, lane, fixed, manifest)
        assert code == 2 and "verification-0" in err, err
        _advance_target(flow)
        target = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
        manifest.write_text(json.dumps({**failing, "verification": passing}), encoding="utf-8")
        code, _, err = _integrate(flow, lane, fixed, manifest, "--restart-review")
        assert code == 2 and "送信を確認できない" in err and head in err, err
        assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target
        assert git_repository.git_output(pathlib.Path(lane["worktree"]), "rev-parse", "HEAD") == fixed
        return

    code, checked, err = _integrate(flow, lane, fixed, manifest, "--check-only")
    assert code == 0 and checked["passed"], err
    code, appended, err = _integrate(flow, lane, fixed, manifest)
    assert code == 0 and appended["phase"] == "finalized", err
    assert appended["integrated_head"] == fixed and appended["verified_base"] == base
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == fixed
    _integrated_report(flow, owner, lane["lane"], fixed, deferred, head)
    code, out, err = _check_publication(flow, base, fixed, *args)
    assert code == 0, err
    assert json.loads(out)["wis"] == [deferred] and json.loads(out)["candidate"] == fixed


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
    code, out, err = _check_publication(flow, base, head, "--record", str(owner), "--wi", deferred)
    assert code == 0, err
    assert json.loads(out)["wis"] == [deferred] and json.loads(out)["candidate"] == head


@pytest.mark.parametrize("case", ["attributed", "unattributed"])
@pytest.mark.cpu_limit(
    5.0,
    reason="採用・公開済みWIのCI修正を統合した後、CI失敗のAWIを割当へ足して同じ承認HEADで延期として追加統合し、"
    "公開前照合までを正規CLIで対照する。",
)
def test_ci_failure_awi_is_appended_as_deferred_at_the_same_head(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    cause, failure = (_add_awi(flow, title) for title in ("CIで失敗した採用済み", "CI失敗"))
    lane = _publication_lane(flow, cause)
    flow.ok("wi", "start-processing", cause, "--target-repo", repo)
    flow.ok("wi", "commit")
    base = _implement(flow, lane, cause)
    adopted = _manifest(flow, [{"name": cause, "commands": [_adopt(flow, cause, base)]}], processed_wis=[cause])
    code, result, err = _integrate(flow, lane, base, adopted)
    assert code == 0 and result["phase"] == "finalized", err
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    work = pathlib.Path(lane["worktree"])
    (work / "src" / "fix.py").write_text("VALUE = 2\n", encoding="utf-8")
    git_repository.commit_all(work, f"fix: CI修正\n\nWI: {cause}\nWI: {failure}")
    if case == "unattributed":
        git_repository.run_git(work, "commit", "--allow-empty", "--quiet", "-m", "fix: 出所不明")
    fixed = git_repository.git_output(work, "rev-parse", "HEAD")
    code, result, err = _integrate(
        flow, lane, fixed, _manifest(flow, [{"name": cause, "commands": []}], processed_wis=[]), "--restart-review"
    )
    assert code == 0 and result["phase"] == "finalized", err
    owner = pathlib.Path(lane["record_path"])
    args = ("--record", str(owner), "--wi", failure)
    code, out, err = _check_publication(flow, base, fixed, "--record", str(owner), "--wi", cause)
    assert code == 1 and not out, (out, err)
    assert ("出所" in err) if case == "unattributed" else (failure in err and "atk lane create" in err), err

    # 割当へ足したCI失敗のAWIを、同じ承認HEADのまま延期として追加統合する。  pyfltr: allow-comment
    _publication_lane(flow, cause, failure)
    _observation_resume(flow, failure, fixed)
    rows = [{"name": cause, "commands": []}, {"name": failure, "commands": []}]
    appended = _manifest(flow, rows, processed_wis=[])
    code, _, err = _integrate(flow, lane, fixed, appended, "--check-only")
    assert code == 2 and failure in err and "processingでない" in err and "start-processing" in err, err
    flow.ok("wi", "start-processing", failure, "--target-repo", repo)
    flow.ok("wi", "commit")
    code, checked, err = _integrate(flow, lane, fixed, appended, "--check-only")
    assert code == 0 and checked["passed"], err
    code, result, err = _integrate(flow, lane, fixed, appended)
    assert code == 0 and result["phase"] == "finalized" and result["integrated_head"] == fixed, err
    saved = json.loads(owner.read_text(encoding="utf-8"))["integration"]["input"]["manifest"]
    assert {row["name"] for row in saved["wis"]} == {cause, failure}
    _integrated_report(flow, owner, lane["lane"], fixed, failure, fixed)
    code, out, err = _check_publication(flow, base, fixed, *args, "--wi", cause)
    if case == "unattributed":
        assert code == 1 and not out and "出所" in err, err
        return
    assert code == 0, err
    assert json.loads(out)["candidate"] == fixed and set(json.loads(out)["wis"]) == {failure, cause}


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


@pytest.mark.cpu_limit(4.0, reason="延期WIを持つ--no-mergeの参加レーンを代表へ集約し、公開前照合を正規CLIで確かめる。")
def test_publication_attributes_deferred_wi_of_no_merge_participant(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    first, second = (_add_awi(flow, title) for title in ("代表", "参加の延期"))
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    primary, member = _publication_lane(flow, first), _publication_lane(flow, second)
    for wi in (first, second):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    first_head = _implement(flow, primary, first)
    second_head = _implement(flow, member, second)
    work = pathlib.Path(primary["worktree"])
    git_repository.run_git(work, "merge", "--no-ff", "-m", "レーンを集約", second_head)
    candidate = git_repository.git_output(work, "rev-parse", "HEAD")
    rows = [{"name": first, "commands": [_adopt(flow, first, first_head)]}]
    code, result, err = _integrate(flow, primary, candidate, _manifest(flow, rows, processed_wis=[first]))
    assert code == 0 and result["phase"] == "finalized", err
    manifest = _manifest(flow, [{"name": second, "commands": []}], processed_wis=[])
    code, result, err = _integrate(flow, member, second_head, manifest, "--no-merge")
    assert code == 0 and result["phase"] == "finalized", err
    member_owner = pathlib.Path(member["record_path"])
    _observation_resume(flow, second, second_head)
    _integrated_report(
        flow, member_owner, member["lane"], second_head, second, second_head, integrated=result["integrated_head"]
    )
    args = ("--record", primary["record_path"], "--record", str(member_owner), "--wi", first, "--wi", second)
    code, out, err = _check_publication(flow, base, candidate, *args)
    assert code == 0, err
    assert sorted(json.loads(out)["wis"]) == sorted([first, second])


@pytest.mark.cpu_limit(3.0, reason="統合範囲に実装を持つinboxの延期候補を割当に置き、統合前照合の拒否を正規CLIで確かめる。")
def test_inbox_wi_whose_resume_commit_is_in_integration_range_is_rejected(flow: _Flow) -> None:
    deferred, idle = (_add_awi(flow, title) for title in ("延期", "未処置"))
    lane = _publication_lane(flow, deferred, idle)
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


@pytest.mark.parametrize("stray", ["unassigned", "other-lane"])
@pytest.mark.cpu_limit(
    4.0, reason="割当外のWIのtrailerを持つ統合を、警告だけで通すか、他のレーンの割当なら黙って通すかを正規CLIで確かめる。"
)
def test_integration_warns_trailer_of_unassigned_wi(flow: _Flow, monkeypatch: pytest.MonkeyPatch, stray: str) -> None:
    allow_lanes(monkeypatch, 2)
    deferred, lane, manifest, _ = _deferred_lane(flow)
    other = _add_awi(flow, "別のWI")
    if stray == "other-lane":
        _publication_lane(flow, other)
    flow.ok("wi", "commit")
    worktree = pathlib.Path(lane["worktree"])
    git_repository.run_git(worktree, "commit", "--allow-empty", "--quiet", "-m", f"fix: 別のWI\n\nWI: {other}")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    for extra in (("--check-only",), ()):
        code, result, err = _integrate(flow, lane, head, manifest, *extra)
        assert code == 0, err
        if stray == "unassigned":
            assert [other in line and "atk lane create" in line for line in result["warnings"]] == [True], result
        else:
            assert "warnings" not in result, result
    assert deferred not in str(result.get("warnings", ""))
