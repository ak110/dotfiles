from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk import config_resolution, payg_launch
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._common import quota_failure, stop_reasons

_RELEASE = NOW + 4 * 86400
_STEP = 60.0


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


@pytest.fixture(name="supervisor")
def _supervisor(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch) -> sv.Supervisor:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: True)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.reject("claude", _RELEASE)
    ops.reject("codex", _RELEASE + 3600)
    return supervisor


def _stop(
    supervisor: sv.Supervisor,
    ops: FakeOps,
    at: float,
    *,
    engine: str = "claude",
    connection: str = "payg",
    quota: quota_failure.Failure | None = None,
) -> None:
    if supervisor.state.orchestrator is None:
        assert supervisor.step(at, "gen-1") == "continue"
    current = supervisor.state.orchestrator
    assert current is not None and ops.status[current] == "running"
    ops.connections[current] = (engine, connection)
    ops.status[current] = "failed"
    if quota is not None:
        ops.quota[current] = quota
    assert supervisor.step(at + _STEP, "gen-1") == "continue"


def _paused(supervisor: sv.Supervisor) -> bool:
    return supervisor.state.failure_pause_until is not None


def test_repeated_stops_on_one_payg_connection_drop_only_that_connection(
    supervisor: sv.Supervisor, ops: FakeOps, capsys: pytest.CaptureFixture[str]
) -> None:
    for index in range(sv.FAILURE_LIMIT - 1):
        _stop(supervisor, ops, NOW + index * _STEP)
        assert not _paused(supervisor) and not ops.rejected(stop_reasons.PAYG)
    assert ops.arguments[-1]["payg_only_engines"] == ["claude", "codex"]
    _stop(supervisor, ops, NOW + 2 * _STEP)

    assert not _paused(supervisor)
    assert ops.rejected(stop_reasons.PAYG) == {"claude": _RELEASE}
    assert ops.arguments[-1]["excluded_engines"] == ["claude"]
    assert ops.arguments[-1]["payg_only_engines"] == ["codex"]
    assert supervisor.state.orchestrator is not None and ops.status[supervisor.state.orchestrator] == "running"
    output = capsys.readouterr().out
    assert "claudeの従量課金" in output and sv.clock(_RELEASE) in output

    for index in range(sv.FAILURE_LIMIT - 1):
        _stop(supervisor, ops, NOW + (3 + index) * _STEP, engine="codex")
        assert not _paused(supervisor) and "codex" not in ops.rejected(stop_reasons.PAYG)
    _stop(supervisor, ops, NOW + 5 * _STEP, engine="codex")
    assert not _paused(supervisor)
    assert ops.rejected(stop_reasons.PAYG) == {"claude": _RELEASE, "codex": _RELEASE + 3600}
    assert supervisor.waiting and supervisor.state.pending_handoff is not None


def test_dropped_payg_returns_with_the_engine_after_the_deadline(supervisor: sv.Supervisor, ops: FakeOps) -> None:
    for index in range(sv.FAILURE_LIMIT):
        _stop(supervisor, ops, NOW + index * _STEP)
    _stop(supervisor, ops, _RELEASE + 1, engine="codex")
    assert ops.arguments[-1].get("excluded_engines") is None
    assert ops.arguments[-1]["payg_only_engines"] == ["codex"], "期限を過ぎたClaudeは通常の候補へ戻る"


@pytest.mark.parametrize(
    "other",
    [("codex", "payg"), ("claude", "subscription"), ("claude", "credits")],
    ids=["other-engine", "subscription", "credits"],
)
@pytest.mark.parametrize("position", range(sv.FAILURE_LIMIT))
def test_mixed_stops_pause_as_before(supervisor: sv.Supervisor, ops: FakeOps, other: tuple[str, str], position: int) -> None:
    for index in range(sv.FAILURE_LIMIT):
        engine, connection = other if index == position else ("claude", "payg")
        _stop(supervisor, ops, NOW + index * _STEP, engine=engine, connection=connection)
    assert _paused(supervisor)
    assert not ops.rejected(stop_reasons.PAYG) and not supervisor.state.payg_stops


def test_payg_chosen_without_the_request_pauses_as_before(supervisor: sv.Supervisor, ops: FakeOps) -> None:
    ops.clear_connections("claude", [stop_reasons.SUBSCRIPTION], NOW)
    for index in range(sv.FAILURE_LIMIT):
        _stop(supervisor, ops, NOW + index * _STEP)
    assert ops.arguments[-1]["payg_only_engines"] == ["codex"]
    assert _paused(supervisor) and not ops.rejected(stop_reasons.PAYG)


def test_launch_failure_among_the_stops_pauses_as_before(supervisor: sv.Supervisor, ops: FakeOps) -> None:
    ops.launch_results[f"orchestrator:{supervisor.state.launch_attempt}"] = "failed"
    supervisor.step(NOW, "gen-1")
    assert len(supervisor.state.failures) == 1
    for index in range(1, sv.FAILURE_LIMIT):
        _stop(supervisor, ops, NOW + index * _STEP)
    assert _paused(supervisor) and not ops.rejected(stop_reasons.PAYG)


def test_old_stops_neither_pause_nor_drop(supervisor: sv.Supervisor, ops: FakeOps) -> None:
    later = NOW + supervisor_records.FAILURE_WINDOW_SECONDS + _STEP
    _stop(supervisor, ops, NOW)
    for index in range(sv.FAILURE_LIMIT - 1):
        _stop(supervisor, ops, later + index * _STEP)
    assert not _paused(supervisor) and not ops.rejected(stop_reasons.PAYG)
    assert len(supervisor.state.failures) == len(supervisor.state.payg_stops) == sv.FAILURE_LIMIT - 1


def test_quota_stop_keeps_its_own_handling(supervisor: sv.Supervisor, ops: FakeOps) -> None:
    rejected = {"payg": quota_failure.Connection(quota_failure.CREDIT_SHORTAGE)}
    quota = quota_failure.Failure(quota_failure.CREDIT_SHORTAGE, engine="claude", connections=rejected)
    _stop(supervisor, ops, NOW, quota=quota)
    assert not supervisor.state.failures and not supervisor.state.payg_stops
    assert "claude" in ops.rejected(stop_reasons.PAYG)
    assert ops.arguments[-1]["payg_only_engines"] == ["codex"]


def test_spent_credits_keep_the_subscription_and_pause_only_when_repeated(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    quota = quota_failure.Failure(quota_failure.CREDIT_SHORTAGE, engine="codex")
    for index in range(sv.FAILURE_LIMIT):
        assert not _paused(supervisor)
        _stop(supervisor, ops, NOW + index * _STEP, engine="codex", connection="credits", quota=quota)
        assert not ops.rejected() and not ops.rejected(stop_reasons.PAYG)
    assert _paused(supervisor)


def test_request_seen_with_a_changed_choice_keeps_only_the_common_engines(
    supervisor: sv.Supervisor, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = f"orchestrator:{supervisor.state.launch_attempt}"
    monkeypatch.setattr(payg_launch, "available", lambda engine, _role: engine == "codex")
    ops.launch_results[key] = "pending"
    supervisor.step(NOW, "gen-1")
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: True)
    del ops.launch_results[key]
    supervisor.step(NOW + _STEP, "gen-1")
    assert ops.arguments[-1]["payg_only_engines"] == ["claude", "codex"]
    assert supervisor.state.orchestrator_payg == ["codex"]


def test_no_candidate_after_the_drop_waits_without_a_pause(
    supervisor: sv.Supervisor, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_resolution, "stage_model_candidates", lambda *_args: ("claude:opus/medium", "user"))
    for index in range(sv.FAILURE_LIMIT - 1):
        _stop(supervisor, ops, NOW + index * _STEP)
    starts = len(ops.arguments)
    _stop(supervisor, ops, NOW + 2 * _STEP)
    state = supervisor.state
    assert ops.rejected(stop_reasons.PAYG)["claude"] == _RELEASE
    assert len(ops.arguments) == starts
    assert supervisor.waiting and not _paused(supervisor)
    assert not state.failures and state.pending_handoff is not None
