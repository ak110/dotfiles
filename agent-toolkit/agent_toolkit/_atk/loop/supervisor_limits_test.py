"""利用上限の間に代わりの接続の会話が止まり続けた時は、UWIを出さずに原因と復旧の見込みを示す。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import pathlib

import pytest

from agent_toolkit._atk.loop import orchestrator_status, supervisor_limits, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps

_RELEASE = NOW + 86400
_LIMITED = ("claude", "payg")
_INTERVAL = sv.FAILURE_PAUSE_SECONDS // 2


class _Ops(FakeOps):
    """破棄した会話の照会が、実際のagents_serverと同じく終わった時の状態を返し続ける。  pyfltr: allow-comment"""

    def stop(self, session_id: str) -> None:
        self.stopped.append(session_id)


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return _Ops(tmp_path)


@pytest.fixture(name="supervisor")
def _supervisor(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch) -> sv.Supervisor:
    monkeypatch.setattr(supervisor_limits, "observed_reset", lambda _engine, _now: _RELEASE)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    return supervisor


def _keep_stopping(
    supervisor: sv.Supervisor,
    ops: FakeOps,
    *connections: tuple[str | None, str | None],
    start: float = NOW,
    unauthenticated: bool = False,
) -> float:
    """会話を順に`connections`の接続で失敗させ、通知の期限を過ぎるまで止め続ける。  pyfltr: allow-comment"""
    at = start
    for index in range(sv.FAILURE_LIMIT * 4):
        at += _INTERVAL
        current = supervisor.state.orchestrator
        if current is not None and ops.status.get(current) == "running":
            engine, connection = connections[index % len(connections)]
            if engine is not None and connection is not None:
                ops.connections[current] = (engine, connection)
            if unauthenticated:
                ops.unauthenticated.add(current)
            ops.status[current] = "failed"
        assert supervisor.step(at, "gen-1") == "continue"
    return at


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("connection", ["payg", "credits"])
def test_stops_during_the_limit_show_the_cause_without_a_uwi(
    supervisor: sv.Supervisor, ops: FakeOps, capsys: pytest.CaptureFixture[str], engine: str, connection: str
) -> None:
    at = NOW
    while supervisor.state.failure_pause_until is None:
        at += 60
        current = supervisor.state.orchestrator
        assert current is not None
        ops.connections[current] = (engine, connection)
        ops.status[current] = "failed"
        supervisor.step(at, "gen-1")
    release = sv.clock(_RELEASE)
    waits = "".join(orchestrator_status.launch_waits(dataclasses.asdict(supervisor.state)))
    stopped = json.loads((supervisor.directory / "stopped.json").read_text(encoding="utf-8"))["detail"]
    for text in (waits, stopped, capsys.readouterr().out):
        assert f"{engine}のサブスクリプションの利用上限" in text and release in text

    _keep_stopping(supervisor, ops, (engine, connection), start=at)
    assert not ops.notified
    output = capsys.readouterr().out
    assert "失敗し続けている" in output and release in output


@pytest.mark.parametrize(
    "connections",
    [
        (("claude", "subscription"),),
        (("claude", "inherit"),),
        (("claude", "api"),),
        ((None, None),),
        (_LIMITED, _LIMITED, ("claude", "subscription")),
    ],
    ids=["subscription", "inherit", "legacy-api", "unknown", "mixed"],
)
def test_other_stops_are_still_notified_once(
    supervisor: sv.Supervisor, ops: FakeOps, connections: tuple[tuple[str | None, str | None], ...]
) -> None:
    _keep_stopping(supervisor, ops, *connections)
    assert len(ops.notified) == 1


def test_authentication_failure_during_the_limit_is_notified(supervisor: sv.Supervisor, ops: FakeOps) -> None:
    _keep_stopping(supervisor, ops, _LIMITED, unauthenticated=True)
    assert len(ops.notified) == 1


def test_exclusion_without_an_observed_limit_is_notified(
    supervisor: sv.Supervisor, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """残高不足や週次枠の保護でもengineを外すため、外していることは上限の根拠にしない。  pyfltr: allow-comment"""
    monkeypatch.setattr(supervisor_limits, "observed_reset", lambda _engine, _now: None)
    supervisor.state.rejected_engines = {"claude": NOW + 30 * 86400}
    _keep_stopping(supervisor, ops, _LIMITED)
    assert len(ops.notified) == 1


def test_a_later_unrelated_cause_is_notified_from_the_first_failure(supervisor: sv.Supervisor, ops: FakeOps) -> None:
    at = _keep_stopping(supervisor, ops, _LIMITED)
    assert not ops.notified
    since = supervisor.state.failure_streaks[sv.STOPS]["since"]
    first = at
    while not ops.notified:
        at += 60
        assert at - first <= sv.FAILURE_PAUSE_SECONDS + supervisor_records.FAILURE_WINDOW_SECONDS
        current = supervisor.state.orchestrator
        if current is not None and ops.status.get(current) == "running":
            ops.connections[current] = ("claude", "subscription")
            ops.status[current] = "failed"
        supervisor.step(at, "gen-1")
    assert supervisor.state.failure_streaks[sv.STOPS]["since"] == since
    assert f"{int((at - since) // 60)}分" in ops.notified[0]
