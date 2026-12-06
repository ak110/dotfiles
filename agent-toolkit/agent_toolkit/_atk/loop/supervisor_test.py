"""監督が統括を起こし、交代させ、止まる振る舞い。外部（agents_server）は偽物の操作で置き換える。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Iterable, Mapping
from typing import Any

import pytest

from agent_toolkit._atk.loop import supervisor as sv

NOW = 1_800_000_000.0


class FakeOps:
    def __init__(self) -> None:
        self.status: dict[str, str | None] = {}
        self.tokens: dict[str, float] = {}
        self.entries: list[dict[str, Any]] = []
        self.sent: list[tuple[str, str]] = []
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.notified: list[str] = []
        self.send_ok = True
        self.counter = 0

    def _new(self) -> str:
        self.counter += 1
        session = f"orch-{self.counter}"
        self.status[session] = "running"
        return session

    def start(self, key: str, arguments: Mapping[str, Any]) -> sv.Launch:
        self.started.append(key)
        return sv.Launch("started", self._new())

    def stop(self, session_id: str) -> None:
        self.stopped.append(session_id)
        self.status[session_id] = None

    @property
    def handoffs(self) -> list[str]:
        return self.stopped

    def info(self, session_id: str) -> sv.SessionInfo:
        return sv.SessionInfo(self.status.get(session_id), self.tokens.get(session_id), 1_000_000)

    def send(self, session_id: str, text: str) -> bool:
        if self.send_ok:
            self.sent.append((session_id, text))
            self.status[session_id] = "running"
        return self.send_ok

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return list(self.entries)

    def notify(self, title: str) -> None:
        self.notified.append(title)

    def end(self, session: str, status: str = "completed") -> None:
        seq = len(self.entries) + 1
        self.entries.append(
            {"seq": seq, "row": {"session_id": session, "status": status, "agent_message_path": f"/r/{session}-{seq}.md"}}
        )


@pytest.fixture(name="ops")
def _ops() -> FakeOps:
    return FakeOps()


def _started(tmp_path: pathlib.Path, ops: FakeOps) -> tuple[sv.Supervisor, str]:
    supervisor = sv.Supervisor(tmp_path, ops)
    supervisor.step(NOW, "gen-1")
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    return supervisor, orchestrator


def test_worker_end_reaches_the_orchestrator_once_after_its_turn(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 5, "gen-1")
    assert not ops.sent, "統括のturnの実行中は送らない"

    ops.status[orchestrator] = "completed"
    ops.end(orchestrator)
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1
    assert "worker-a" in ops.sent[0][1]
    assert orchestrator not in ops.sent[0][1], "統括自身のturn終了は伝言にしない"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1, "同じ終了を二度送らない"


def test_a_restarted_supervisor_neither_loses_nor_repeats(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    ops.end("worker-b")

    again = sv.Supervisor(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    again.step(NOW + 20, "gen-1")
    assert [text.count("担当 worker-") for _, text in ops.sent] == [1, 1]
    assert "worker-b" in ops.sent[1][1]
    assert ops.started == ["orchestrator:1"], "起動し直しで統括を二重に起動しない"


def test_a_failed_send_is_retried(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.send_ok = False
    supervisor.step(NOW + 10, "gen-1")
    ops.send_ok = True
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1]


def test_handoff_request_rotates_at_the_turn_boundary(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    note = tmp_path / "handoffs" / f"{orchestrator}.md"
    (tmp_path / "handoff.json").write_text(json.dumps({"session_id": orchestrator, "note": str(note)}), encoding="utf-8")
    supervisor.step(NOW + 5, "gen-1")
    assert not ops.handoffs, "turnの実行中は交代しない"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert ops.handoffs == [orchestrator]
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator)

    ops.status[successor] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    text = ops.sent[-1][1]
    assert ops.sent[-1][0] == successor and "交代" in text and str(note) in text


def test_handoff_request_from_another_session_is_ignored(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    (tmp_path / "handoff.json").write_text(json.dumps({"session_id": "someone-else", "note": "x"}), encoding="utf-8")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.handoffs


def test_context_usage_is_announced_once_then_the_ceiling_forces_rotation(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.tokens[orchestrator] = sv.HANDOFF_TOKENS + 1
    for index in range(2):
        ops.end(f"worker-{index}")
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 10 + index, "gen-1")
    assert ["handoff --file" in text for _, text in ops.sent] == [True, False]
    assert not ops.handoffs, "目安を超えただけでは交代させない"

    ops.tokens[orchestrator] = sv.CEILING_TOKENS + 1
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 30, "gen-1")
    assert ops.handoffs == [orchestrator]


def test_distribution_update_rotates_the_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-2")
    assert ops.handoffs == [orchestrator]


def test_a_stopped_orchestrator_is_replaced_and_repeated_failures_stop(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    outcomes = []
    for index in range(sv.FAILURE_LIMIT):
        current = supervisor.state.orchestrator
        assert current is not None
        ops.status[current] = "failed"
        outcomes.append(supervisor.step(NOW + 10 + index, "gen-1"))
    assert outcomes[:-1] == ["continue"] * (sv.FAILURE_LIMIT - 1)
    assert outcomes[-1] == "stop"
    assert ops.handoffs[0] == orchestrator
    assert ops.notified and (tmp_path / "stopped.json").exists()


def test_user_message_and_quiet_period_wake_the_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 60, "gen-1")
    assert not ops.sent, "契機が無ければ起こさない"

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "1.json").write_text(json.dumps({"text": "lane-02を止めて"}), encoding="utf-8")
    supervisor.step(NOW + 70, "gen-1")
    assert "lane-02を止めて" in ops.sent[-1][1]
    assert not list(inbox.glob("*.json")), "送った伝言は送信済みへ移す"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 70 + sv.IDLE_WAKE_SECONDS, "gen-1")
    assert "定期" in ops.sent[-1][1]


def test_stop_request_ends_at_the_turn_boundary(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    (tmp_path / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(NOW + 5, "gen-1") == "continue"
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 10, "gen-1") == "stop"
