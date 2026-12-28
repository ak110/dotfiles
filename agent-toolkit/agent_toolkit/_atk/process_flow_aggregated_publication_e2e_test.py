from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk.wi import partial_record
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _fix as _fix
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _published as _published
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _state as _state

pytestmark = pytest.mark.timeout(120)


@pytest.mark.cpu_limit(5.0, reason="2レーンを集約し、参加レーンのWIの処置の前後で統合と公開前の照合を対照する。")
def test_aggregate_is_published_after_every_wi_is_settled(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    first, second = (_add_awi(flow, title) for title in ("代表", "参加"))
    base = _track(flow)
    primary, member = _publication_lane(flow, first), _publication_lane(flow, second)
    _start(flow, first, second)
    _implement(flow, primary, first)
    second_head = _implement(flow, member, second)
    work = pathlib.Path(primary["worktree"])
    git_repository.run_git(work, "merge", "--no-ff", "-m", "レーンを集約", second_head)
    candidate = git_repository.git_output(work, "rev-parse", "HEAD")
    code, _, err = _integrate(flow, primary, candidate)
    assert code == 2 and f"{second}: 別のレーン（" in err and second_head[:12] in err, err
    assert first not in err, err
    draft = flow.tmp / "partial.md"
    draft.write_text(partial_record.body(candidate), encoding="utf-8")
    flow.ok("wi", "edit", second, "--append", "--body-file", str(draft), "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    _finalize(flow, primary, candidate)
    assert _published(flow, base, candidate) == {first: "adopted", second: "partial"}
    _finalize(flow, member, second_head, "--adopt", second)
    assert _published(flow, base, candidate) == {first: "adopted", second: "adopted"}


@pytest.mark.parametrize("sent", [True, False], ids=["sent", "unsent"])
@pytest.mark.cpu_limit(5.0, reason="採用済みのWIのCI修正を、元の統合の送信前後で正規CLIの統合から照合まで通す。")
def test_ci_fix_of_settled_wi_is_published(flow: _Flow, sent: bool) -> None:
    wi = _add_awi(flow, "修正元")
    base = _track(flow)
    lane = _publication_lane(flow, wi)
    _start(flow, wi)
    head = _implement(flow, lane, wi)
    _finalize(flow, lane, head)
    if sent:
        base = _track(flow)
    fixed = _fix(lane, wi)
    _finalize(flow, lane, fixed)
    assert _published(flow, base, fixed) == {wi: "adopted"}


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
        _finalize(flow, lane, head)
        flow.ok("lane", "delete", "--lane", lane["lane"])
    base = _track(flow)
    fixer = _publication_lane(flow, failure)
    _start(flow, failure)
    head = _fix(fixer, first, second, failure)
    _finalize(flow, fixer, head)
    assert _published(flow, base, head) == dict.fromkeys((first, second, failure), "adopted")
