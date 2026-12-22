"""統合した変更を公開前に照合する公開CLIの通し試験（統合の形ごとの受理と、処置を終えていないWI・古いrefの拒否）。

CI修正と集約は`process_flow_aggregated_publication_e2e_test.py`、延期は`process_flow_deferred_publication_e2e_test.py`、
差し戻しと途中成果は`process_flow_returned_publication_e2e_test.py`にある。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _fix as _fix
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _published as _published
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest
from agent_toolkit._testing.process_flow_support import _state as _state

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(4.0, reason="実Gitで部分統合し、同じ候補の照合を公開先・基点・候補の違いと所有登録の有無で対照する。")
def test_publication_lists_settled_wis_and_rejects_stale_refs(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    first, pending, other = (_add_awi(flow, title) for title in ("今回", "未処置", "他レーン"))
    base = _track(flow)
    lane = _publication_lane(flow, first, pending)
    _start(flow, first)
    _implement(flow, lane, first)
    head = _fix(lane)
    _finalize(flow, lane, head, [{"name": first, "commands": [_adopt(flow, first, head)]}, {"name": pending, "commands": []}])
    code, out, err = _check_publication(flow, base, head)
    assert code == 0, err
    result = json.loads(out)
    assert result["wis"] == [{"name": first, "settlement": "adopted"}] and result["commits_without_wi"] == 1

    second = _publication_lane(flow, other)
    _start(flow, other)
    candidate = _implement(flow, second, other)
    _finalize(flow, second, candidate, [{"name": other, "commands": [_adopt(flow, other, candidate)]}])
    assert _published(flow, base, candidate) == {first: "adopted", other: "adopted"}
    # 所有登録を回収しても、照合はcommitとWIだけを読むため変わらない。  pyfltr: allow-comment
    flow.ok("lane", "delete", "--lane", second["lane"])
    assert not pathlib.Path(second["record_path"]).exists()
    assert _published(flow, base, candidate) == {first: "adopted", other: "adopted"}

    # 後続のレーンが統合先を進めた後も、手前の候補の範囲だけを照合する。  pyfltr: allow-comment
    assert _published(flow, base, head) == {first: "adopted"}
    for outside in (
        git_repository.git_output(flow.repo, "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "統合先にない変更"),
        head[:12],
    ):
        code, out, err = _check_publication(flow, base, outside)
        assert code == 1 and not out and "候補" in err and "次の操作: 公開先の追跡ref" in err, err
    _track(flow, head)
    code, out, err = _check_publication(flow, base, candidate)
    assert code == 1 and not out and "公開先の基点" in err and head in err, err
    assert _published(flow, head, candidate) == {other: "adopted"}

    fetch_url = git_repository.git_output(flow.repo, "remote", "get-url", "origin")
    git_repository.run_git(flow.repo, "remote", "set-url", "--push", "origin", "https://github.com/test/push-only.git")
    code, _, err = _check_publication(flow, head, candidate)
    assert code == 1 and "取得先と送信先が同じ公開先ではない" in err
    git_repository.run_git(flow.repo, "remote", "set-url", "--push", "origin", fetch_url)
    git_repository.run_git(flow.repo, "config", "--unset-all", "remote.origin.fetch")
    git_repository.run_git(flow.repo, "config", "--add", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/main")
    code, _, err = _check_publication(flow, head, candidate)
    assert code == 1 and "同名branch" in err


@pytest.mark.cpu_limit(4.0, reason="同じレーンを送信前に2回統合し、間に他レーンの統合を挟んだ候補を照合する。")
def test_publication_accepts_second_integration_before_sending(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    first, second, other = (_add_awi(flow, title) for title in ("前回", "次回", "他レーン"))
    base = _track(flow)
    lane = _publication_lane(flow, first, second)
    _start(flow, first, second, other)
    head = _implement(flow, lane, first)
    _finalize(flow, lane, head, [{"name": first, "commands": [_adopt(flow, first, head)]}, {"name": second, "commands": []}])
    other_lane = _publication_lane(flow, other)
    between = _implement(flow, other_lane, other)
    _finalize(flow, other_lane, between, [{"name": other, "commands": [_adopt(flow, other, between)]}])
    head = _implement(flow, lane, second)
    rows = [{"name": first, "commands": []}, {"name": second, "commands": [_adopt(flow, second, head)]}]
    candidate = _finalize(flow, lane, head, rows)
    assert _published(flow, base, candidate) == dict.fromkeys((first, second, other), "adopted")


@pytest.mark.cpu_limit(4.0, reason="WIの処置の前に最終化が止まった統合を照合し、同じ入力の再開の後に通ることを対照する。")
def test_publication_rejects_integration_stopped_before_settlement(flow: _Flow) -> None:
    wi = _add_awi(flow, "途中停止")
    base = _track(flow)
    lane = _publication_lane(flow, wi)
    _start(flow, wi)
    head = _implement(flow, lane, wi)
    gate = flow.tmp / "gate"
    stop = [sys.executable, "-c", f"import pathlib, sys; sys.exit(not pathlib.Path({str(gate)!r}).exists())"]
    manifest = _manifest(flow, [{"name": wi, "commands": [stop, _adopt(flow, wi, head)]}], processed_wis=[wi])
    assert _integrate(flow, lane, head, manifest)[0] != 0
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == head
    code, out, err = _check_publication(flow, base, head)
    assert code == 1 and not out and f"- {wi}（状態 processing）: {head}" in err and "atk lane integrate" in err, err
    gate.touch()
    code, result, err = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert _published(flow, base, head) == {wi: "adopted"}


@pytest.mark.parametrize("state", ["inbox", "hold"])
@pytest.mark.cpu_limit(5.0, reason="処置を終えていないWIのcommitを持つ統合と、--forceで進めた候補の照合の拒否を確かめる。")
def test_idle_wi_commit_is_rejected_before_integration_and_publication(flow: _Flow, state: str) -> None:
    wi, stray = (_add_awi(flow, title) for title in ("今回", "割当外"))
    base = _track(flow)
    lane = _publication_lane(flow, wi)
    _start(flow, wi)
    if state == "hold":
        flow.ok("wi", "hold", stray, "--target-repo", str(flow.repo))
        flow.ok("wi", "commit")
    _implement(flow, lane, wi)
    head = _fix(lane, stray)
    rows = [{"name": wi, "commands": [_adopt(flow, wi, head)]}]
    manifest = _manifest(flow, rows, processed_wis=[wi])
    for extra in (("--check-only",), ()):
        code, _, err = _integrate(flow, lane, head, manifest, *extra)
        assert code == 2 and f"- {stray}（状態 {state}）: {head}" in err and "start-processing" in err, err
        assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == base and _state(flow, wi) == "processing"
    code, _, err = _integrate(flow, lane, head, manifest, "--force", "--reason", "対照")
    assert code == 0, err
    code, out, err = _check_publication(flow, base, head)
    assert code == 1 and not out and f"- {stray}（状態 {state}）: {head}" in err and f"- {wi}" not in err, err


@pytest.mark.cpu_limit(4.0, reason="反映後の観測だけを残す先行を持つWIの統合を、公開済みの先行と合わせて照合する。")
def test_publication_accepts_dependent_of_observed_wi(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    prior, wi = (_add_awi(flow, title) for title in ("先行", "後続"))
    flow.ok("wi", "set-dependencies", wi, "--add", prior, "--target-repo", str(flow.repo))
    lane = _publication_lane(flow, prior)
    _start(flow, prior)
    sent = _implement(flow, lane, prior)
    _observation_resume(flow, prior, sent)
    _finalize(flow, lane, sent, [{"name": prior, "commands": []}])
    base = _track(flow)
    later = _publication_lane(flow, wi)
    flow.ok("wi", "return-to-inbox", prior, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    head = _implement(flow, later, wi)
    _finalize(flow, later, head, [{"name": wi, "commands": [_adopt(flow, wi, head)]}])
    assert _published(flow, base, head) == {wi: "adopted"}


@pytest.mark.parametrize("ahead", [False, True], ids=["integrated", "commit-after-finalization"])
@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(4.0, reason="未送信のレーンの強制回収の後の照合と、統合していないcommitを持つレーンの保持を対照する。")
def test_forced_deletion_keeps_unsent_commits(flow: _Flow, ahead: bool) -> None:
    wi = _add_awi(flow, "未送信")
    base = _track(flow)
    lane = _publication_lane(flow, wi)
    _start(flow, wi)
    head = _implement(flow, lane, wi)
    _finalize(flow, lane, head, [{"name": wi, "commands": [_adopt(flow, wi, head)]}])
    tip = _fix(lane, wi) if ahead else head
    code, out, err = flow.atk("lane", "delete", "--lane", lane["lane"], "--force", "--reason", "対照")
    result = json.loads(out)
    if ahead:
        assert code == 1 and not result["removed"] and "統合先へ含まれない変更" in result["retained"][0]["reason"], err
        assert git_repository.git_output(flow.repo, "rev-parse", lane["branch"]) == tip
        assert pathlib.Path(lane["worktree"], "src", "fix.py").is_file()
    else:
        assert code == 0 and result["removed"] == [lane["lane"]], err
        assert not pathlib.Path(lane["record_path"]).exists()
    assert _published(flow, base, head) == {wi: "adopted"}
