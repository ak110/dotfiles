"""集約した統合とCI修正を公開前に照合する公開CLIの通し試験。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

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


@pytest.mark.cpu_limit(5.0, reason="2レーンを集約し、参加レーンの最終化の前後で同じ候補の照合を対照する。")
def test_aggregate_is_published_after_every_lane_is_finalized(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    first, second = (_add_awi(flow, title) for title in ("代表", "参加"))
    base = _track(flow)
    primary, member = _publication_lane(flow, first), _publication_lane(flow, second)
    _start(flow, first, second)
    first_head, second_head = _implement(flow, primary, first), _implement(flow, member, second)
    work = pathlib.Path(primary["worktree"])
    git_repository.run_git(work, "merge", "--no-ff", "-m", "レーンを集約", second_head)
    candidate = git_repository.git_output(work, "rev-parse", "HEAD")
    _finalize(flow, primary, candidate, [{"name": first, "commands": [_adopt(flow, first, first_head)]}])
    code, out, err = _check_publication(flow, base, candidate)
    assert code == 1 and not out and f"- {second}（状態 processing）: {second_head}" in err and f"- {first}" not in err, err
    rows = [{"name": second, "commands": [_adopt(flow, second, second_head)]}]
    code, _, err = _integrate(flow, member, second_head, _manifest(flow, rows))
    assert code == 2 and "trailerが無い" not in err and "--no-mergeを付けて" in err, err
    _finalize(flow, member, second_head, rows, "--no-merge")
    assert _published(flow, base, candidate) == {first: "adopted", second: "adopted"}


@pytest.mark.parametrize("settlement", ["adopted", "observation"])
@pytest.mark.parametrize("sent", [True, False], ids=["sent", "unsent"])
@pytest.mark.cpu_limit(5.0, reason="採用済み・観測待ちのWIのCI修正を、元の統合の送信前後で正規CLIの統合から照合まで通す。")
def test_ci_fix_of_settled_wi_is_published(flow: _Flow, settlement: str, sent: bool) -> None:
    wi = _add_awi(flow, "修正元")
    base = _track(flow)
    lane = _publication_lane(flow, wi)
    _start(flow, wi)
    head = _implement(flow, lane, wi)
    if settlement == "observation":
        _observation_resume(flow, wi, head)
    commands = [_adopt(flow, wi, head)] if settlement == "adopted" else []
    _finalize(flow, lane, head, [{"name": wi, "commands": commands}])
    if sent:
        base = _track(flow)
    fixed = _fix(lane, wi)
    if settlement == "observation":
        # 統合前の検査は、未公開の範囲にある実装commitを記録が示すことを求める。  pyfltr: allow-comment
        _observation_resume(flow, wi, fixed)
    _finalize(flow, lane, fixed, [{"name": wi, "commands": []}])
    assert _published(flow, base, fixed) == {wi: settlement}


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(6.0, reason="2レーンで採用・送信したWIを別の1レーンで直したCI修正を、正規CLIの統合から照合まで通す。")
def test_ci_fix_lane_covering_wis_of_other_lanes_is_published(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 3)
    first, second, failure = (_add_awi(flow, title) for title in ("一つ目", "二つ目", "CI失敗"))
    _track(flow)
    for wi in (first, second):
        lane = _publication_lane(flow, wi)
        _start(flow, wi)
        head = _implement(flow, lane, wi)
        _finalize(flow, lane, head, [{"name": wi, "commands": [_adopt(flow, wi, head)]}])
        flow.ok("lane", "delete", "--lane", lane["lane"])
    base = _track(flow)
    fixer = _publication_lane(flow, failure)
    _start(flow, failure)
    head = _fix(fixer, first, second, failure)
    _finalize(flow, fixer, head, [{"name": failure, "commands": [_adopt(flow, failure, head)]}])
    assert _published(flow, base, head) == dict.fromkeys((first, second, failure), "adopted")
