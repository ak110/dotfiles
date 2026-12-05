"""容量の遷移表（`next_capacity`）と、窓の値の出所（`window`）と、容量の評価を畳み込む遷移を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import typing

import pytest

from agent_toolkit._atk.loop import capacity, machine
from agent_toolkit._atk.loop import model as m

NOW = 1_800_000_000.0
CALM = m.QcdWindow(ready_in_queue=5, active_lanes=1)


@pytest.mark.parametrize(
    ("prev", "window", "lanes", "calm"),
    [
        pytest.param(m.Capacity(lanes=3), CALM.model_copy(update={"cpu_pressure": 0.95}), 2, 0, id="CPUの負荷で減らす"),
        pytest.param(m.Capacity(lanes=3), CALM.model_copy(update={"usage_headroom": 0.1}), 2, 0, id="利用枠の不足で減らす"),
        pytest.param(m.Capacity(lanes=3), CALM.model_copy(update={"integration_wait_p50": 1801}), 2, 0, id="統合待ちで減らす"),
        pytest.param(m.Capacity(lanes=3), CALM.model_copy(update={"conflicts": 2}), 2, 0, id="競合で減らす"),
        pytest.param(m.Capacity(lanes=1, calm=1), CALM.model_copy(update={"conflicts": 5}), 1, 0, id="最小は1"),
        pytest.param(m.Capacity(lanes=1), CALM, 1, 1, id="穏やかな窓が1回では増やさない"),
        pytest.param(m.Capacity(lanes=1, calm=1), CALM, 2, 0, id="穏やかな窓が2回続けば増やす"),
        pytest.param(
            m.Capacity(lanes=2, calm=1),
            CALM.model_copy(update={"ready_in_queue": 2, "active_lanes": 2}),
            2,
            2,
            id="待ちが無ければ増やさない",
        ),
        pytest.param(m.Capacity(lanes=6, calm=1), CALM, 6, 2, id="最大は6"),
        pytest.param(
            m.Capacity(lanes=1, calm=1), CALM.model_copy(update={"selecting": False}), 1, 2, id="選定の停止中は増やさない"
        ),
        pytest.param(m.Capacity(lanes=2, calm=1, cap=2), CALM, 2, 2, id="ユーザーの上限を超えない"),
        pytest.param(
            m.Capacity(lanes=2, calm=1), CALM.model_copy(update={"cpu_pressure": 0.9}), 3, 0, id="閾値ちょうどは減らさない"
        ),
    ],
)
def test_next_capacity(prev: m.Capacity, window: m.QcdWindow, lanes: int, calm: int) -> None:
    after = capacity.next_capacity(prev, window, NOW)
    assert (after.lanes, after.calm) == (lanes, calm)
    assert after.window == window and after.evaluated_at == NOW
    assert after.changed_at == (NOW if lanes != prev.lanes else prev.changed_at)
    assert str(lanes) in after.reason


def _closed(at: float, created: float, wait: float | None, outcome: typing.Any = "adopted") -> m.ClosedLane:
    return m.ClosedLane(lane_id="l", repo="r", wis=("w.md",), outcome=outcome, at=at, created_at=created, integration_wait=wait)


def _decision(outcome: str, at: float) -> m.DecisionLine:
    return m.DecisionLine(judgment_id=f"j-{outcome}-{at}", kind="accept", outcome=outcome, summary="s", at=at)


def test_window_reads_the_last_two_hours_of_the_state() -> None:
    old = NOW - capacity.WINDOW_SECONDS - 1
    waiting = m.Lane(
        lane_id="lane-02",
        uid="u-2",
        repo="r",
        wis=("x.md",),
        phase=m.LanePhase.INTEGRATION_REVIEW,
        phase_since=NOW - 900,
        created_at=NOW - 3000,
        accepted=True,
        accepted_at=NOW - 900,
    )
    state = m.LoopState(
        lanes={"lane-02": waiting},
        closed_lanes=(
            _closed(NOW - 100, NOW - 3700, 300),
            _closed(NOW - 50, NOW - 1850, 100),
            _closed(old, old - 99999, 99999),
            _closed(NOW - 10, NOW - 20, None, "returned"),
        ),
        recent_decisions=(
            _decision("accept", NOW - 10),
            _decision("revise", NOW - 20),
            _decision("stale", NOW - 30),
            _decision("revise", old),
        ),
        conflicts_at=(old, NOW - 5),
        queue=m.QueueSnapshot(
            rows=(m.QueueRow(file="a.md", repo="r", type="AWI", state="inbox", ready=True, priority="normal", summary="a"),)
        ),
    )
    window = capacity.window(state, NOW, cpu_pressure=0.5, usage_headroom=0.4)
    assert window == m.QcdWindow(
        integration_wait_p50=300,
        lead_time_p50=2700,
        rework_rate=0.5,
        conflicts=1,
        cpu_pressure=0.5,
        usage_headroom=0.4,
        ready_in_queue=1,
        active_lanes=1,
        selecting=False,
    )


def test_capacity_increase_starts_a_selection_and_is_reported() -> None:
    row = m.QueueRow(file="a.md", repo="r", type="AWI", state="inbox", ready=True, priority="normal", summary="a")
    busy = m.Lane(
        lane_id="lane-01", uid="u-1", repo="r", wis=("w.md",), phase=m.LanePhase.IMPLEMENTING, phase_since=NOW, created_at=NOW
    )
    state = m.LoopState(
        scheduler_id="x",
        last_seq=3,
        selection_paused=False,
        lanes={"lane-01": busy},
        capacity=m.Capacity(lanes=1, calm=1),
        queue=m.QueueSnapshot(rows=(row, row.model_copy(update={"file": "b.md"}))),
        last_report_at=NOW,
        last_select_at=NOW,
    )
    body = m.CapacityObserved(cpu_pressure=0.2, usage_headroom=0.8)
    transition = machine.step(state, m.Event(seq=4, at=NOW, key="capacity:1", body=body))
    assert transition.state.capacity.lanes == 2
    assert [effect.kind for effect in transition.effects] == ["start_judgment"]
    (pending,) = transition.state.judgments.values()
    assert isinstance(pending.input, m.SelectInput) and pending.input.free == 1
    assert pending.input.qcd.window is not None and pending.input.qcd.window.ready_in_queue == 2
