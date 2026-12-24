"""WIごとの扱いが混ざったレーンを、作成から公開前の照合まで公開CLIで通す。

扱いを決める条件の全ての組は`lane_treatments_test.py`が持ち、ここでは実GitとWIの保存先で混ざり方と再開を確かめる。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_create, lane_records, worktree_usage
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _fix as _fix
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _published as _published
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _create_lane as _create_lane
from agent_toolkit._testing.process_flow_support import _finalization_stopped as _finalization_stopped
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _ready as _ready
from agent_toolkit._testing.process_flow_support import _state as _state

pytestmark = [pytest.mark.timeout(180), pytest.mark.usefixtures("own_process_tree")]


@pytest.mark.cpu_limit(12.0, reason="6件の扱いが混ざったレーンの2回の統合を、作成から公開前の照合まで通す。")
def test_mixed_treatments_are_integrated_twice_and_published(flow: _Flow) -> None:
    titles = ("採用", "続ける", "不採用", "差し戻し", "手を付けていない", "終了済み", "上流")
    adopted, continued, rejected, returned, untouched, done, upstream = (_add_awi(flow, title) for title in titles)
    assigned = (adopted, continued, rejected, returned, untouched, done)
    base = _track(flow)
    lane = _publication_lane(flow, *assigned)
    _start(flow, *assigned)
    for wi in (adopted, continued, returned):
        _implement(flow, lane, wi)
    head = _implement(flow, lane, done)
    # 公開を急ぐ担当が、統合の前に採用を済ませた。  pyfltr: allow-comment
    flow.ok("wi", "adopt", done, "--target-repo", str(flow.repo), "--note=先に採用した")
    flow.ok("wi", "commit")
    chosen = ("--continue", continued, "--reject", f"{rejected}=効果がない", "--return", f"{returned}={upstream}")

    code, checked, err = _integrate(flow, lane, head, *chosen, "--check-only")
    assert code == 0 and checked["check_only"], err
    shown = {line.partition(": ")[0]: line.partition(": ")[2].partition("（")[0] for line in checked["treatments"]}
    assert shown == {
        adopted: "採用",
        continued: "続ける",
        rejected: "不採用",
        returned: "差し戻し",
        untouched: "手を付けていない",
        done: "終了済み",
    }
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == base

    code, integrated, err = _integrate(flow, lane, head, *chosen)
    assert code == 0 and integrated["phase"] == "finalized", err
    assert f"{continued}の残りを同じレーンで" in integrated["next_action"] and "終える" not in integrated["next_action"]
    assert {wi: _state(flow, wi) for wi in assigned} == {
        adopted: "adopted",
        continued: "processing",
        rejected: "rejected",
        returned: "inbox",
        untouched: "processing",
        done: "adopted",
    }
    settled = {adopted: "adopted", continued: "partial", returned: "partial", done: "adopted"}
    assert _published(flow, base, head) == settled
    # 上流を待って戻したWIは、上流が終わるまで選ばれない。  pyfltr: allow-comment
    ready = _ready(flow)
    assert upstream in ready and returned not in ready

    # 2回目の統合。処置を終えたWIは、未公開のcommitが統合先に残っていても指定を要しない。  pyfltr: allow-comment
    second = _implement(flow, lane, untouched)
    _finalize(flow, lane, second)
    assert _state(flow, untouched) == "adopted" and _state(flow, continued) == "processing"
    assert _published(flow, base, second) == settled | {untouched: "adopted"}
    last = _fix(lane, continued)
    _finalize(flow, lane, last, "--adopt", continued)
    assert _published(flow, base, last) == settled | {untouched: "adopted", continued: "adopted"}


@pytest.mark.cpu_limit(6.0, reason="別のレーンが先に統合したWIの扱いを、選ぶまで止めることと、選んだ後の採用を通す。")
def test_commit_already_in_target_stops_until_treatment_is_chosen(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    wi, following = (_add_awi(flow, title) for title in ("先に入った", "次"))
    base = _track(flow)
    lane = _publication_lane(flow, wi, following)
    _start(flow, wi, following)
    landed = _implement(flow, lane, wi)
    git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", landed)
    head = _implement(flow, lane, following)
    for extra in (("--check-only",), ()):
        code, _, err = _integrate(flow, lane, head, *extra)
        assert code == 2 and f"- {wi}: `WI:`の行を持つcommitが既に統合先にあり" in err and f"- {following}" not in err, err
    assert _state(flow, wi) == "processing"
    _finalize(flow, lane, head, "--adopt", f"{wi}={landed}")
    assert _published(flow, base, head) == {wi: "adopted", following: "adopted"}


@pytest.mark.parametrize("change", ["reviewed-head", "target-worktree"])
@pytest.mark.cpu_limit(8.0, reason="最終化で止まった統合を、HEADか統合先の作業ツリーが変わった後に最後まで進める。")
def test_stopped_finalization_finishes_after_head_or_target_changed(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    first, second = (_add_awi(flow, title) for title in ("一つ目", "二つ目"))
    base = _track(flow)
    lane = _publication_lane(flow, first, second)
    _start(flow, first, second)
    _implement(flow, lane, first)
    head = _implement(flow, lane, second)
    git_repository.run_git(flow.repo, "switch", "--quiet", "-c", "work")
    target = flow.tmp / "target"
    git_repository.run_git(flow.repo, "worktree", "add", "--quiet", str(target), "main")
    with _finalization_stopped(monkeypatch, second):
        assert _integrate(flow, lane, head)[0] == 2
    assert (_state(flow, first), _state(flow, second)) == ("adopted", "processing")
    flow.ok("wi", "commit")

    if change == "reviewed-head":
        latest = _fix(lane, second)
        # 前の取り込みの採否を終えてから、新しい変更も続けて取り込む。  pyfltr: allow-comment
        _finalize(flow, lane, latest)
        assert git_repository.git_output(target, "rev-parse", "HEAD") == latest
        head = latest
        git_repository.run_git(flow.repo, "worktree", "remove", "--force", str(target))
        git_repository.run_git(flow.repo, "switch", "--quiet", "main")
    else:
        git_repository.run_git(flow.repo, "worktree", "remove", "--force", str(target))
        git_repository.run_git(flow.repo, "switch", "--quiet", "main")
        _finalize(flow, lane, head)
    assert (_state(flow, first), _state(flow, second)) == ("adopted", "adopted")
    assert _published(flow, base, head) == {first: "adopted", second: "adopted"}


@pytest.mark.parametrize("option", ["reject", "adopt", "return", "note"])
@pytest.mark.cpu_limit(6.0, reason="扱いを指定した統合を採否の途中で止め、同じ指定と違う指定の再実行を対照する。")
def test_same_choices_resume_a_stopped_finalization(flow: _Flow, monkeypatch: pytest.MonkeyPatch, option: str) -> None:
    chosen, following = (_add_awi(flow, title) for title in ("先", "後"))
    lane = _publication_lane(flow, chosen, following)
    _start(flow, chosen, following)
    head = _implement(flow, lane, following)
    options = {
        "reject": ("--reject", f"{chosen}=効果がない"),
        "adopt": ("--adopt", f"{chosen}={head[:12]}"),
        "return": ("--return", chosen),
        "note": ("--adopt", chosen, "--note", f"{chosen}=調べた"),
    }[option]
    expected = {"reject": "rejected", "adopt": "adopted", "return": "inbox", "note": "adopted"}[option]
    with _finalization_stopped(monkeypatch, following):
        assert _integrate(flow, lane, head, *options)[0] == 2
    assert (_state(flow, chosen), _state(flow, following)) == (expected, "processing")
    flow.ok("wi", "commit")
    code, _, err = _integrate(flow, lane, head, "--continue", chosen)
    assert code == 2 and f"{chosen}: 統合後の操作の一部を済ませたため" in err, err
    _finalize(flow, lane, head, *options)
    assert (_state(flow, chosen), _state(flow, following)) == (expected, "adopted")
    _finalize(flow, lane, head, *options)


@pytest.mark.cpu_limit(8.0, reason="同じmerge_branchの一部を差し戻したレーンで、無関係なWIだけの2回目の統合を通す。")
def test_second_integration_ignores_group_settled_by_the_first(flow: _Flow) -> None:
    first, returned, other = (_add_awi(flow, title) for title in ("組の採用", "組の差し戻し", "無関係"))
    for wi in (first, returned):
        path = wi_entry_files.entry_path(flow.notes, wi)
        path.write_text(path.read_text(encoding="utf-8").replace("---\n", "---\nmerge_branch: topic\n", 1), encoding="utf-8")
    git_repository.commit_all(flow.notes, "組にする")
    flow.ok("wi", "commit")
    lane = _publication_lane(flow, first, returned, other)
    _start(flow, first, returned, other)
    head = _implement(flow, lane, first)
    code, _, err = _integrate(flow, lane, head)
    assert code == 2 and "同じmerge_branchの未終了のWIが不足" in err, err
    for wi, options in ((first, ("--return", returned)), (other, ())):
        head = head if wi == first else _implement(flow, lane, wi)
        _finalize(flow, lane, head, *options)
    assert [_state(flow, wi) for wi in (first, returned, other)] == ["adopted", "inbox", "adopted"]


@pytest.mark.cpu_limit(8.0, reason="差し戻したWIを、同じレーンと別のレーンへ割り当て直した時の残りの数え方を対照する。")
@pytest.mark.parametrize("taker", ["same-lane", "other-lane", "listed", "waiting"])
def test_returned_wi_counts_only_in_the_lane_that_restarted_it(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, taker: str
) -> None:
    allow_lanes(monkeypatch, 2)
    monkeypatch.setattr(worktree_usage, "process_activity", lambda _worktree: None)
    returned, adopted, upstream, added = (_add_awi(flow, title) for title in ("差し戻し", "採用", "上流", "後から足す"))
    lane = _create_lane(flow, "lane-01", returned, adopted)
    head = _implement(flow, lane, adopted)
    _finalize(flow, lane, head, "--return", f"{returned}={upstream}" if taker == "waiting" else returned)

    def allocation() -> dict[str, Any]:
        return lane_records.allocation(json.loads(pathlib.Path(lane["record_path"]).read_text(encoding="utf-8")))

    assert allocation()["integrated"] and _state(flow, returned) == "inbox"
    if taker == "other-lane":
        _create_lane(flow, "lane-02", returned)
        assert _state(flow, returned) == "processing" and allocation()["integrated"]
        # 別のレーンが処理中の間の保留と、処置を終えた後の回収は、着手し直しの記録で変わらない。  pyfltr: allow-comment
        assert flow.atk("lane", "delete", "--lane", "lane-01")[0] == 1
        flow.ok("wi", "adopt", returned, "--target-repo", str(flow.repo), "--note=別のレーンで終えた")
        assert json.loads(flow.ok("lane", "delete", "--lane", "lane-01"))["removed"] == ["lane-01"]
        return
    if taker in {"listed", "waiting"}:
        # 別のWIを足すために割当の全件を並べただけでは、差し戻したWIに着手しない。  pyfltr: allow-comment
        assert _create_lane(flow, "lane-01", returned, adopted, added)["started_wis"] == [added]
        assert _state(flow, returned) == "inbox" and allocation()["remaining_wis"] == [added]
        return
    _start(flow, returned)
    assert _create_lane(flow, "lane-01", returned, adopted)["started_wis"] == []
    assert allocation() == {"lane_wis": sorted([returned, adopted]), "remaining_wis": [returned], "integrated": False}
    code, _, err = flow.atk(
        "lane", "create", "--repo", str(flow.repo), "--base-branch", "main", "--lane", "lane-02", "--wi", returned
    )
    assert code != 0 and "lane-01" in err, err


@pytest.mark.cpu_limit(8.0, reason="割り当て直しの着手の直前に、同じWIの別のレーンへの割り当てを割り込ませる。")
@pytest.mark.parametrize("restarted", [False, True])
def test_overlapping_assignments_leave_returned_wi_in_one_lane(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, restarted: bool
) -> None:
    allow_lanes(monkeypatch, 2)
    monkeypatch.setattr(worktree_usage, "process_activity", lambda _worktree: None)
    returned, adopted = (_add_awi(flow, title) for title in ("差し戻し", "採用"))
    lane = _create_lane(flow, "lane-01", returned, adopted)
    _finalize(flow, lane, _implement(flow, lane, adopted), "--return", returned)
    if restarted:
        _start(flow, returned)
    claim = lane_create._claim  # noqa: SLF001
    other = ("lane", "create", "--repo", str(flow.repo), "--base-branch", "main", "--lane", "lane-02", "--wi", returned)
    codes: list[int] = []

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(lane_create, "_claim", claim)
        codes.append(flow.atk(*other)[0])
        return claim(*args, **kwargs)

    monkeypatch.setattr(lane_create, "_claim", interrupted)
    _create_lane(flow, "lane-01", returned, adopted)
    records = [
        json.loads(path.read_text(encoding="utf-8")) for path in pathlib.Path(lane["record_path"]).parent.glob("lane-0?.json")
    ]
    holders = [record["lane"] for record in records if returned in lane_records.allocation(record)["remaining_wis"]]
    assert holders == (["lane-01"] if restarted else ["lane-02"]) and (codes == [0]) is not restarted


@pytest.mark.cpu_limit(
    4.0,
    reason="今回は扱わないWIの実装commitが統合範囲にある統合を拒否し、外せば通ることを正規CLIで確かめる。",
)
def test_integration_rejects_commit_of_left_wi(flow: _Flow) -> None:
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
    target = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    for extra in (("--check-only",), ()):
        code, _, err = _integrate(flow, lane, reviewed, "--leave", continuing, *extra)
        assert code == 2 and f"- {continuing}: 扱わないWIのcommitが統合の範囲にある" in err and f"- {regular}" not in err, err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target
    # pyfltr: allow-comment 処理を続けるWIのcommitを統合範囲から外せば、処置済みWIだけで統合できる。
    git_repository.run_git(worktree, "reset", "--hard", "--quiet", start)
    reviewed = _implement(flow, lane, regular)
    code, integrated, err = _integrate(flow, lane, reviewed, "--leave", continuing)
    assert code == 0 and integrated["phase"] == "finalized", err
    assert _state(flow, continuing) == "processing"


@pytest.mark.parametrize("no_merge", [False, True], ids=["merge", "no-merge"])
@pytest.mark.cpu_limit(5.0, reason="途中成果と差し戻しを1つの統合で最終化し、記録が示す先端と公開前の照合を見る。")
def test_partial_and_returned_wis_are_recorded_and_published(flow: _Flow, no_merge: bool) -> None:
    partial, returned = (_add_awi(flow, title) for title in ("継続", "差し戻し"))
    base = _track(flow)
    lane = _publication_lane(flow, partial, returned)
    _start(flow, partial, returned)
    _implement(flow, lane, partial)
    head = _implement(flow, lane, returned)
    if no_merge:
        git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", head)
    _finalize(flow, lane, head, "--continue", partial, "--return", returned)
    for wi in (partial, returned):
        assert partial_record.heads(wi_entry_files.entry_path(flow.notes, wi).read_text(encoding="utf-8")) == {head}
    assert _published(flow, base, head) == {partial: "partial", returned: "partial"}
