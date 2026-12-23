"""WIごとの扱いが混ざったレーンを、作成から公開前の照合まで公開CLIで通す。

扱いを決める条件の全ての組は`lane_treatments_test.py`が持ち、ここでは実GitとWIの保存先で混ざり方と再開を確かめる。
pyfltr: allow-comment
"""

from __future__ import annotations

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _fix as _fix
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _published as _published
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _finalization_stopped as _finalization_stopped
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _ready as _ready
from agent_toolkit._testing.process_flow_support import _state as _state

pytestmark = [pytest.mark.timeout(180), pytest.mark.usefixtures("own_process_tree")]


@pytest.mark.cpu_limit(12.0, reason="7件の扱いが混ざったレーンの2回の統合を、作成から公開前の照合まで通す。")
def test_mixed_treatments_are_integrated_twice_and_published(flow: _Flow) -> None:
    titles = ("採用", "観測待ち", "続ける", "不採用", "差し戻し", "手を付けていない", "終了済み", "上流")
    adopted, observed, continued, rejected, returned, untouched, done, upstream = (_add_awi(flow, title) for title in titles)
    assigned = (adopted, observed, continued, rejected, returned, untouched, done)
    base = _track(flow)
    lane = _publication_lane(flow, *assigned)
    _start(flow, *assigned)
    for wi in (adopted, continued, returned, done):
        _implement(flow, lane, wi)
    head = _implement(flow, lane, observed)
    _observation_resume(flow, observed, head)
    # 公開を急ぐ担当が、統合の前に採用を済ませた。  pyfltr: allow-comment
    flow.ok("wi", "adopt", done, "--target-repo", str(flow.repo), "--note=先に採用した")
    flow.ok("wi", "commit")
    chosen = ("--continue", continued, "--reject", f"{rejected}=効果がない", "--return", f"{returned}={upstream}")

    code, checked, err = _integrate(flow, lane, head, *chosen, "--check-only")
    assert code == 0 and checked["passed"], err
    shown = {line.partition(": ")[0]: line.partition(": ")[2].partition("（")[0] for line in checked["treatments"]}
    assert shown == {
        adopted: "採用",
        observed: "観測待ち",
        continued: "続ける",
        rejected: "不採用",
        returned: "差し戻し",
        untouched: "手を付けていない",
        done: "終了済み",
    }
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == base

    _finalize(flow, lane, head, *chosen)
    assert {wi: _state(flow, wi) for wi in assigned} == {
        adopted: "adopted",
        observed: "processing",
        continued: "processing",
        rejected: "rejected",
        returned: "inbox",
        untouched: "processing",
        done: "adopted",
    }
    settled = {adopted: "adopted", observed: "observation", continued: "partial", returned: "partial", done: "adopted"}
    assert _published(flow, base, head) == settled
    # 上流を待って戻したWIは、上流が終わるまで選ばれない。  pyfltr: allow-comment
    ready = _ready(flow)
    assert upstream in ready and returned not in ready

    # 2回目の統合。処置を終えたWIと観測待ちのWIは、未公開のcommitが統合先に残っていても指定を要しない。  pyfltr: allow-comment
    second = _implement(flow, lane, untouched)
    _finalize(flow, lane, second)
    assert _state(flow, untouched) == "adopted" and _state(flow, observed) == _state(flow, continued) == "processing"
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
        assert _integrate(flow, lane, head, "--target-worktree", str(target))[0] == 2
    assert (_state(flow, first), _state(flow, second)) == ("adopted", "processing")
    flow.ok("wi", "commit")

    if change == "reviewed-head":
        latest = _fix(lane, second)
        # 新しいHEADを前の統合の結果として扱うと、その成果が統合先に入らないまま採用になる。  pyfltr: allow-comment
        for extra in ((), ("--force", "--reason", "対照")):
            code, _, err = _integrate(flow, lane, latest, *extra)
            assert code == 2 and f"--reviewed-head {head}" in err and "新しいHEADは、その後に" in err, err
        assert _state(flow, second) == "processing"
        _finalize(flow, lane, head)
        assert _state(flow, second) == "adopted" and git_repository.git_output(target, "rev-parse", "HEAD") == head
        _finalize(flow, lane, latest)
        assert git_repository.git_output(target, "rev-parse", "HEAD") == latest
        head = latest
        git_repository.run_git(flow.repo, "worktree", "remove", "--force", str(target))
        git_repository.run_git(flow.repo, "switch", "--quiet", "main")
    else:
        git_repository.run_git(flow.repo, "worktree", "remove", "--force", str(target))
        git_repository.run_git(flow.repo, "switch", "--quiet", "main")
        code, _, err = _integrate(flow, lane, head)
        assert code == 2 and "--force --reason" in err, err
        _finalize(flow, lane, head, "--force", "--reason", "統合先の作業ツリーを作り直した")
    assert (_state(flow, first), _state(flow, second)) == ("adopted", "adopted")
    assert _published(flow, base, head) == {first: "adopted", second: "adopted"}
