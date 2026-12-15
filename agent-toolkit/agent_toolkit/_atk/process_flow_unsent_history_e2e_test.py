"""未送信の最終化を履歴へ移して同じレーンを再び統合し、公開前検査が全ての未送信の統合を照合する公開CLIの通し試験。

補助は`agent_toolkit/_testing/process_flow_publication_support.py`を共有する。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _integrated_report as _integrated_report
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_publication_support import _proof as _proof
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _generate as _generate
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)


def _finalize(flow: _Flow, lane: dict, wi: str, rows: list[dict], *, head: str | None = None) -> str:
    """WIを実装して採用する統合を最終化し、統合結果を返す。  pyfltr: allow-comment"""
    repo = str(flow.repo)
    flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    head = head or _implement(flow, lane, wi)
    wis = [{"name": wi, "commands": [_adopt(flow, wi, head)]}, *rows]
    manifest = _manifest(flow, wis, processed_wis=[wi])
    code, checked, err = _integrate(flow, lane, head, manifest, "--check-only")
    assert code == 0 and checked["passed"], err
    code, result, err = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    return result["integrated_head"]


@pytest.mark.parametrize("case", ["unsent", "sent", "history-removed"])
@pytest.mark.cpu_limit(4.0, reason="2レーンの統合で統合先が進んだ後の再統合と公開前照合を、送信の有無と履歴の欠落で対照する。")
def test_reintegration_after_other_lane_keeps_unsent_finalization(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    allow_lanes(monkeypatch, 2)
    first, second, other = (_add_awi(flow, title) for title in ("前回の統合", "次の統合", "他レーン"))
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    lane = _publication_lane(flow, first, second)
    previous = _finalize(flow, lane, first, [{"name": second, "commands": []}])
    other_lane = _publication_lane(flow, other)
    advanced = _finalize(flow, other_lane, other, [])
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == advanced != previous
    if case == "sent":
        git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", previous)
        base = previous

    # pyfltr: allow-comment 前回分が未送信で統合先が他レーンの統合で進んでも、同じレーンの次の統合は最終化まで進む。
    latest = _finalize(flow, lane, second, [{"name": first, "commands": []}])
    owner = pathlib.Path(lane["record_path"])
    saved = json.loads(owner.read_text(encoding="utf-8"))
    history = saved.get("unsent_finalizations", [])
    assert [entry["integrated_head"] for entry in history] == ([] if case == "sent" else [previous])
    groups = ("--record", str(owner), "--wi", second, "--record", other_lane["record_path"], "--wi", other)
    if case == "sent":
        code, out, err = _check_publication(flow, base, latest, *groups)
        assert code == 0 and sorted(json.loads(out)["wis"]) == sorted([second, other]), err
        return
    if case == "history-removed":
        owner.write_text(
            json.dumps({key: value for key, value in saved.items() if key != "unsent_finalizations"}), encoding="utf-8"
        )
        for extra in ((), ("--wi", first)):
            code, out, err = _check_publication(flow, base, latest, *groups, *extra)
            assert code == 1 and not out, err
        return
    code, _, err = _check_publication(flow, base, latest, *groups)
    assert code == 1 and first in err, err
    code, out, err = _check_publication(flow, base, latest, *groups, "--wi", first)
    assert code == 0, err
    assert sorted(json.loads(out)["wis"]) == sorted([first, second, other])


@pytest.mark.cpu_limit(
    3.0, reason="未送信の前回統合を基点にするfix-forwardのCI修正を正規CLIで統合し、公開前照合までを確かめる。"
)
def test_fix_forward_on_unsent_finalization(flow: _Flow) -> None:
    fixed_wi, idle = (_add_awi(flow, title) for title in ("修正対象", "未処置"))
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    lane = _publication_lane(flow, fixed_wi, idle)
    previous = _finalize(flow, lane, fixed_wi, [{"name": idle, "commands": []}])
    worktree = pathlib.Path(lane["worktree"])
    (worktree / "src" / "fix.py").write_text("VALUE = 2\n", encoding="utf-8")
    fix = git_repository.commit_all(worktree, f"fix: push前の検査の失敗を直す\n\nWI: {fixed_wi}")
    manifest = _manifest(flow, [{"name": fixed_wi, "commands": []}, {"name": idle, "commands": []}], processed_wis=[])
    code, checked, err = _integrate(flow, lane, fix, manifest, "--check-only")
    assert code == 0 and checked["passed"], err
    code, result, err = _integrate(flow, lane, fix, manifest)
    assert code == 0 and result["phase"] == "finalized" and result["integrated_head"] == fix, err
    owner = pathlib.Path(lane["record_path"])
    history = json.loads(owner.read_text(encoding="utf-8"))["unsent_finalizations"]
    assert [(entry["integrated_head"], entry["verified_base"], entry["processed_wis"]) for entry in history] == [
        (previous, base, [fixed_wi])
    ]
    code, out, err = _check_publication(flow, base, fix, "--record", str(owner), "--wi", fixed_wi)
    assert code == 0, err
    assert json.loads(out)["wis"] == [fixed_wi] and json.loads(out)["candidate"] == fix


@pytest.mark.parametrize("case", ["unreadable", "other-target", "selection"])
@pytest.mark.cpu_limit(4.0, reason="履歴へ移せない未送信の最終化を正規CLIで拒否し、所有登録を変えないことを確かめる。")
def test_unsent_finalization_is_kept_when_it_cannot_move_to_history(flow: _Flow, case: str) -> None:
    second, first = (_add_awi(flow, title) for title in ("次の統合", "前回の統合"))
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    lane = _publication_lane(flow, second, first)
    previous = _finalize(flow, lane, first, [{"name": second, "commands": []}])
    owner = pathlib.Path(lane["record_path"])
    saved = json.loads(owner.read_text(encoding="utf-8"))
    if case == "unreadable":
        del saved["integration"]["verified_base"]
    elif case == "other-target":
        other = flow.tmp / "other-target"
        git_repository.run_git(flow.repo, "worktree", "add", "--quiet", "--detach", str(other), previous)
        saved["integration"]["input"]["target"] = str(other)
    owner.write_text(json.dumps(saved), encoding="utf-8")
    selection = _generate(flow, {second: lane["lane"]})[0] if case == "selection" else None
    before = owner.read_bytes()
    if selection is not None:
        argv = ("--repo", str(flow.repo), "--base-branch", "main", "--lane", lane["lane"], "--selection-file", str(selection))
        code, _, err = flow.atk("lane", "create", *argv)
    else:
        head = _implement(flow, lane, second)
        manifest = _manifest(
            flow,
            [{"name": second, "commands": [_adopt(flow, second, head)]}, {"name": first, "commands": []}],
            processed_wis=[second],
        )
        code, _, err = _integrate(flow, lane, head, manifest)
    expected = {"unreadable": "記録を読めない", "other-target": "前回の統合先", "selection": "選定原本のある割当へ切り替える"}
    assert code and "履歴へ移せない" in err and expected[case] in err and "次の操作: 前回分を先に送信" in err, err
    assert owner.read_bytes() == before
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == previous


@pytest.mark.parametrize("case", ["same-file", "after-adopted", "after-deferred"])
@pytest.mark.cpu_limit(6.0, reason="送信前に重ねたCI修正と、処置・延期を持つ未送信の統合に続くCI修正を--ci-fixで照合する。")
def test_ci_fix_is_checked_with_unsent_finalizations(flow: _Flow, case: str) -> None:
    wi, extra = (_add_awi(flow, title) for title in ("延期して公開済み", "未送信の前回分"))
    repo = str(flow.repo)
    lane = _publication_lane(flow, wi, extra)
    flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    base = _implement(flow, lane, wi)
    rows = [{"name": name, "commands": []} for name in (wi, extra)]
    _observation_resume(flow, wi, base)
    assert _integrate(flow, lane, base, _manifest(flow, rows, processed_wis=[]))[0] == 0
    owner = pathlib.Path(lane["record_path"])
    prior = _integrated_report(flow, owner, lane["lane"], base, wi, base)
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    start = base
    expected = [wi]
    if case == "after-adopted":
        start = _finalize(flow, lane, extra, [{"name": wi, "commands": []}])
        expected.append(extra)
    elif case == "after-deferred":
        flow.ok("wi", "start-processing", extra, "--target-repo", repo)
        flow.ok("wi", "commit")
        start = _implement(flow, lane, extra)
        _observation_resume(flow, extra, start)
        assert _integrate(flow, lane, start, _manifest(flow, rows, processed_wis=[]))[0] == 0
        _integrated_report(flow, owner, lane["lane"], start, extra, start)
        expected.append(extra)
    work = pathlib.Path(lane["worktree"])
    heads = []
    for value in (2, 3) if case == "same-file" else (2,):
        (work / "src" / "fix.py").write_text(f"VALUE = {value}\n", encoding="utf-8")
        heads.append(git_repository.commit_all(work, f"fix: CI修正{value}"))
        code, _, err = _integrate(flow, lane, heads[-1], _manifest(flow, rows, processed_wis=[]))
        assert code == 0, err
    head = heads[-1]
    names = [argument for name in expected for argument in ("--wi", name)]
    args = ("--record", str(owner), *names, "--ci-fix", _proof(flow, lane, wi, base, head, heads, prior, start=start))
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 0, err
    assert sorted(json.loads(out)["wis"]) == sorted(expected)


@pytest.mark.cpu_limit(4.0, reason="延期の統合と報告に続くCI修正の統合を報告し、両方が未送信の範囲の公開前照合を対照する。")
def test_deferred_report_is_read_after_ci_fix_report_without_wis(flow: _Flow) -> None:
    deferred, idle = (_add_awi(flow, title) for title in ("延期", "未処置"))
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    lane = _publication_lane(flow, deferred, idle)
    flow.ok("wi", "start-processing", deferred, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    implemented = _implement(flow, lane, deferred)
    _observation_resume(flow, deferred, implemented)
    manifest = _manifest(flow, [{"name": name, "commands": []} for name in (deferred, idle)], processed_wis=[])
    code, _, err = _integrate(flow, lane, implemented, manifest)
    assert code == 0, err
    owner = pathlib.Path(lane["record_path"])
    report = _integrated_report(flow, owner, lane["lane"], implemented, deferred, implemented)

    # pyfltr: allow-comment WI trailerのないCI修正を続けて統合し、WIも延期も書かない報告を最新にする。
    worktree = pathlib.Path(lane["worktree"])
    (worktree / "src" / "fix.py").write_text("VALUE = 2\n", encoding="utf-8")
    fixed = git_repository.commit_all(worktree, "test: CI修正")
    code, _, err = _integrate(flow, lane, fixed, manifest)
    assert code == 0, err
    latest = _integrated_report(flow, owner, lane["lane"], fixed)
    assert json.loads(latest.read_text(encoding="utf-8"))["outcome"]["deferred"] == []

    args = ("--record", str(owner), "--wi", deferred)
    code, out, err = _check_publication(flow, base, fixed, *args)
    assert code == 0, err
    assert json.loads(out)["wis"] == [deferred] and json.loads(out)["candidate"] == fixed
    report.unlink()
    code, out, err = _check_publication(flow, base, fixed, *args)
    assert code == 1 and not out and "公開対象の修正の出所をWI trailerで確認できない" in err and fixed in err, err
