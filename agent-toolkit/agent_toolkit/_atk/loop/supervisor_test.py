"""スーパーバイザーがオーケストレーターを起こし、交代させ、止まる振る舞い。  pyfltr: allow-comment

外部（agents_server）は偽物の操作で置き換える。
"""

from __future__ import annotations

import datetime
import json
import pathlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

import pytest

from agent_toolkit._atk import lane_report
from agent_toolkit._atk.loop import periodic
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._common import context_policy, service_load

NOW = 1_800_000_000.0


class Crash(Exception):
    """スーパーバイザーのプロセスがこの時点でkill -9された。  pyfltr: allow-comment"""


class FakeOps:
    """agents_serverの偽物。  pyfltr: allow-comment"""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.tmp_path = tmp_path
        self.status: dict[str, str | None] = {}
        self.tokens: dict[str, float] = {}
        self.limits: dict[str, float | None] = {}
        self.entries: list[dict[str, Any]] = []
        self.seq = 0
        self.sent: list[tuple[str, str]] = []
        self.replies: list[str | None] = []
        self.launches: list[str] = []
        self.launch_results: dict[str, str] = {}
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.notified: list[str] = []
        self.crash_after: str | None = None
        self.counter = 0
        self.urgent_names: list[str] | None = []
        self.load: service_load.Snapshot | None = None
        self.load_reads = 0
        self.lanes: set[str] | None = set()

    def _crash(self, point: str) -> None:
        if self.crash_after == point:
            self.crash_after = None
            raise Crash(point)

    def start(self, key: str, arguments: Mapping[str, Any]) -> sv.Launch:
        self.launches.append(key)
        if self.launch_results.get(key) in ("failed", "unknown"):
            return sv.Launch(self.launch_results[key], detail="起動の結果")
        if key not in self.started and key not in self.launch_results:
            self.started.append(key)
            self.counter += 1
            self.status[f"orch-{self.counter}"] = "running"
            self.launch_results[key] = f"orch-{self.counter}"
        self._crash("start")
        return sv.Launch("started", self.launch_results[key])

    def stop(self, session_id: str) -> None:
        self.stopped.append(session_id)
        self.status[session_id] = None
        self._crash("stop")

    def info(self, session_id: str) -> sv.SessionInfo:
        limited = session_id in self.limits
        return sv.SessionInfo(
            self.status.get(session_id), self.tokens.get(session_id), 1_000_000, limited, self.limits.get(session_id)
        )

    def send(self, session_id: str, text: str) -> str | None:
        reply = self.replies.pop(0) if self.replies else "reply_started"
        if reply in sv.DELIVERED:
            self.sent.append((session_id, text))
            self.status[session_id] = "running"
        self._crash("send")
        return reply

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return list(self.entries)

    def urgent(self) -> Iterable[str] | None:
        return None if self.urgent_names is None else list(self.urgent_names)

    def notify(self, title: str) -> None:
        self.notified.append(title)

    def _supervisor_id(self) -> str:
        return json.loads((self.tmp_path / "supervisor" / "state.json").read_text(encoding="utf-8"))["supervisor_id"]

    def read_service_load(self) -> service_load.Snapshot | None:
        self.load_reads += 1
        return self.load

    def registered_lanes(self) -> set[str] | None:
        return None if self.lanes is None else set(self.lanes)

    def integration_queue(self) -> list[tuple[str, str, list[str]]]:
        return lane_report.integration_groups(self.tmp_path / "lanes")

    def end(
        self, session: str, status: str = "completed", recipient: str | None = None, next_action: str | None = None
    ) -> None:
        """`session`のturn終了を`recipient`（省略時はスーパーバイザー）の待機が案内した行。  pyfltr: allow-comment"""
        self.seq += 1
        body = self.tmp_path / "results" / f"{session}-{self.seq}.md"
        body.parent.mkdir(exist_ok=True)
        body.write_text(f"{session}の報告", encoding="utf-8")
        self.entries.append(
            {
                "seq": self.seq,
                "keys": [f"end:{session}:{self.seq}:turn-{self.seq}"],
                "recipient": recipient or self._supervisor_id(),
                "row": {"session_id": session, "status": status, "agent_message_path": str(body)}
                | ({"next_action": next_action} if next_action else {}),
            }
        )

    def notice(self, session: str, recipient: str | None = None) -> None:
        """`session`の進捗の通知を`recipient`の待機が案内した行。  pyfltr: allow-comment

        `recipient`の省略時はスーパーバイザー。本文を持たない。
        """
        self.seq += 1
        self.entries.append(
            {
                "seq": self.seq,
                "keys": [f"notice:{session}:notice-{self.seq}"],
                "recipient": recipient or self._supervisor_id(),
                "row": {"session_id": session, "status": "running"},
            }
        )

    def compact(self) -> None:
        """待機記録が古い行を畳み、回収済みの本文も消えた。  pyfltr: allow-comment"""
        for entry in self.entries:
            if "agent_message_path" in entry["row"]:
                pathlib.Path(entry["row"]["agent_message_path"]).unlink(missing_ok=True)
        self.entries = []


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def _started(tmp_path: pathlib.Path, ops: FakeOps) -> tuple[sv.Supervisor, str]:
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    return supervisor, orchestrator


def test_worker_end_reaches_the_orchestrator_once_after_its_turn(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 5, "gen-1")
    assert not ops.sent, "オーケストレーターのturnの実行中は送らない"

    ops.status[orchestrator] = "completed"
    ops.end(orchestrator)
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1
    assert "worker-a" in ops.sent[0][1]
    assert orchestrator not in ops.sent[0][1], "オーケストレーター自身のturn終了は伝言にしない"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1, "同じ終了を二度送らない"


def test_only_turn_ends_addressed_to_the_supervisor_wake_the_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """euryaleの試走（2026-12-06）の待機記録と同じ構成の行を読ませる。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    own = {3, 5, 20}
    others = {11, 13, 15, 27, 28, 34, 47}
    notices_to_lanes = {24, 32, 37, 38, 39, 40, 41, 42, 44, 48, 49, 50}
    notices_to_supervisor = {9, 17}
    for seq in range(1, 52):
        if seq in own:
            ops.end(f"worker-{seq}")
        elif seq in others:
            ops.end(f"reviewer-{seq}", recipient="lane-worker")
        elif seq in notices_to_lanes:
            ops.notice(f"fixer-{seq}", recipient="lane-worker")
        elif seq in notices_to_supervisor:
            ops.notice(f"publisher-{seq}")
        else:
            ops.end(orchestrator)
    ops.status[orchestrator] = "completed"
    ops.replies = [None]
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent and supervisor.state.ingested == 51, "受け取らない行も読み位置は進める"
    supervisor.step(NOW + 15, "gen-1")
    assert [_ids(text) for _, text in ops.sent] == [["end-3", "end-5", "end-20"]], "受理されるまで同じIDで送り直す"

    ops.notice("publisher-52")
    ops.end("reviewer-53", recipient="lane-worker")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1, "スーパーバイザー宛てでない行と通知の行だけでは起こさない"
    assert supervisor.state.ingested == 53


def test_rows_other_than_turn_ends_only_advance_the_read_position(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """スーパーバイザー宛てでも、API再試行の通知や旧版のrunの印など終了でない行では起こさない。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    recipient = supervisor.supervisor_id
    ops.seq = 3
    ops.entries += [
        {
            "seq": 1,
            "keys": ["api-retry:worker:2026-12-06T00:00:00Z"],
            "recipient": recipient,
            "row": {"session_id": "worker", "status": "running"},
        },
        {
            "seq": 2,
            "keys": ["legacy-run:root.json/run-1:worker", "legacy-run:root.json/run-1"],
            "recipient": recipient,
            "row": {"session_id": "worker", "status": "running", "legacy_run": "root.json/run-1"},
        },
        {"seq": 3, "keys": ["legacy-run:root.json/run-2"], "recipient": recipient, "row": {"legacy_run": "root.json/run-2"}},
    ]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent and not supervisor.state.pending
    assert supervisor.state.ingested == 3


def test_turn_ends_with_notices_and_legacy_turn_ends_are_kept(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    recipient = supervisor.supervisor_id
    ops.seq = 2
    ops.entries += [
        {
            "seq": 1,
            "keys": ["end:worker-a:4:turn-4", "notice:worker-a:n-1"],
            "recipient": recipient,
            "row": {"session_id": "worker-a", "status": "completed"},
        },
        {
            "seq": 2,
            "keys": ["legacy-run:root.json/run-1:worker-b", "legacy-run:root.json/run-1"],
            "recipient": recipient,
            "row": {"session_id": "worker-b", "status": "failed", "legacy_run": "root.json/run-1"},
        },
    ]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert [_ids(text) for _, text in ops.sent] == [["end-1", "end-2"]]


def test_a_restarted_supervisor_neither_loses_nor_repeats(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    ops.end("worker-b")

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.status[orchestrator] = "completed"
    again.step(NOW + 20, "gen-1")
    assert [text.count("担当 worker-") for _, text in ops.sent] == [1, 1]
    assert "worker-b" in ops.sent[1][1]
    assert ops.started == ["orchestrator:0"], "起動し直しでオーケストレーターを二重に起動しない"


def test_new_urgent_wi_wakes_the_idle_orchestrator_once_and_again_after_it_was_lowered(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.urgent_names = ["a.md"]
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1 and "a.md" in ops.sent[0][1], "30分の無変化を待たずに起こす"

    ops.status[orchestrator] = "completed"
    ops.urgent_names = None
    supervisor.step(NOW + 20, "gen-1")
    ops.urgent_names = ["a.md"]
    supervisor.step(NOW + 30, "gen-1")
    assert len(ops.sent) == 1, "照会できなかった回と、知らせ済みの急ぎは送り直さない"

    ops.urgent_names = []
    supervisor.step(NOW + 40, "gen-1")
    ops.urgent_names = ["a.md"]
    supervisor.step(NOW + 50, "gen-1")
    assert len(ops.sent) == 2 and "a.md" in ops.sent[1][1], "通常へ戻った後に再び急ぎになれば知らせ直す"
    first, second = (re.search(r"\[(urgent-[^\]]+)\]", text) for _, text in ops.sent)
    assert first and second and first[1] != second[1], (
        "再び急ぎになった回は、オーケストレーターが処理済みとして無視しない別のIDで届く"
    )


def test_a_failed_send_is_retried(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = [None]
    supervisor.step(NOW + 10, "gen-1")
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1]


def test_handoff_request_rotates_at_the_turn_boundary(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    note = tmp_path / "supervisor" / "handoffs" / f"{orchestrator}.md"
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": orchestrator, "note": str(note)}), encoding="utf-8"
    )
    supervisor.step(NOW + 5, "gen-1")
    assert not ops.stopped, "turnの実行中は交代しない"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert ops.stopped == [orchestrator]
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator)

    ops.status[successor] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    text = ops.sent[-1][1]
    assert ops.sent[-1][0] == successor and "交代" in text and str(note) in text


def test_handoff_request_from_another_session_is_ignored(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": "someone-else", "note": "x"}), encoding="utf-8"
    )
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.stopped


def test_context_usage_is_announced_once_then_the_ceiling_forces_rotation(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.tokens[orchestrator] = context_policy.BOUNDARY_TOKENS
    ops.end("worker-at-boundary")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 5, "gen-1")
    assert "handoff --file" not in ops.sent[-1][1], "境界ちょうどでは知らせない"

    ops.tokens[orchestrator] = context_policy.BOUNDARY_TOKENS + 1
    for index in range(2):
        ops.end(f"worker-{index}")
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 10 + index, "gen-1")
    assert ["handoff --file" in text for _, text in ops.sent] == [False, True, False]
    assert not ops.stopped, "目安を超えただけでは交代させない"

    ops.tokens[orchestrator] = context_policy.ROTATION_CEILING_TOKENS
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 30, "gen-1")
    assert ops.stopped == [orchestrator]
    assert context_policy.ROTATION_CEILING_TOKENS < context_policy.HOST_FALLBACK_TOKENS, "ホストの強制圧縮より先に交代させる"


def _boundary(supervisor: sv.Supervisor, ops: FakeOps, now: float, distribution: str) -> None:
    """オーケストレーターのturnが終わった区切りで点検する。  pyfltr: allow-comment"""
    current = supervisor.state.orchestrator
    assert current is not None
    ops.status[current] = "completed"
    supervisor.step(now, distribution)


def _rotations(supervisor: sv.Supervisor) -> list[str]:
    return [record["reason"] for record in supervisor.state.orchestrators[1:]]


def test_distribution_updates_in_a_burst_rotate_once_after_they_settle(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    _boundary(supervisor, ops, NOW + 10, "gen-2")
    assert not ops.stopped, "最初に不一致を見た区切りでは交代しない"
    for index, minute in enumerate((3, 6), start=3):
        _boundary(supervisor, ops, NOW + 10 + minute * 60, f"gen-{index}")
    last_change = NOW + 10 + 6 * 60
    _boundary(supervisor, ops, last_change + sv.DISTRIBUTION_QUIET_SECONDS - 1, "gen-4")
    assert not ops.stopped, "最後の変化から静かになるまで交代しない"
    _boundary(supervisor, ops, last_change + sv.DISTRIBUTION_QUIET_SECONDS, "gen-4")
    assert ops.stopped == [orchestrator]
    assert _rotations(supervisor) == ["配布物の更新"]
    assert supervisor.state.distribution == "gen-4" and supervisor.state.distribution_seen is None
    _boundary(supervisor, ops, last_change + 2 * sv.DISTRIBUTION_QUIET_SECONDS, "gen-4")
    assert _rotations(supervisor) == ["配布物の更新"], "採用した後は交代しない"


def test_distribution_updates_that_never_settle_rotate_after_the_limit(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    first = NOW + 10
    now = first
    for index in range(2, 100):
        now = first + (index - 2) * 300
        if now - first >= sv.DISTRIBUTION_LIMIT_SECONDS:
            break
        _boundary(supervisor, ops, now, f"gen-{index}")
        assert not ops.stopped
    latest = f"gen-{index}"
    ops.status[orchestrator] = "running"
    supervisor.step(now, latest)
    assert not ops.stopped, "上限を過ぎてもturnを中断しない"
    _boundary(supervisor, ops, now + 60, latest)
    assert ops.stopped == [orchestrator] and supervisor.state.distribution == latest
    _boundary(supervisor, ops, now + 120, f"gen-{index + 1}")
    assert len(ops.stopped) == 1, "続く変化は新しい不一致として扱う"


def test_distribution_back_to_the_adopted_value_clears_the_record(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    _boundary(supervisor, ops, NOW + 10, "gen-2")
    _boundary(supervisor, ops, NOW + 20, "gen-1")
    assert supervisor.state.distribution_seen is None
    _boundary(supervisor, ops, NOW + 10 + sv.DISTRIBUTION_LIMIT_SECONDS, "gen-1")
    assert not ops.stopped


@pytest.mark.parametrize("cause", ["failed", "handoff", "ceiling"])
def test_other_rotations_do_not_wait_and_adopt_the_current_distribution(
    tmp_path: pathlib.Path, ops: FakeOps, cause: str
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    _boundary(supervisor, ops, NOW + 10, "gen-2")
    if cause == "handoff":
        (tmp_path / "supervisor" / "handoff.json").write_text(
            json.dumps({"session_id": orchestrator, "note": "x"}), encoding="utf-8"
        )
    if cause == "ceiling":
        ops.tokens[orchestrator] = context_policy.ROTATION_CEILING_TOKENS + 1
    ops.status[orchestrator] = "failed" if cause == "failed" else "completed"
    supervisor.step(NOW + 20, "gen-2")
    assert ops.stopped == [orchestrator]
    assert supervisor.state.distribution == "gen-2" and supervisor.state.distribution_seen is None
    _boundary(supervisor, ops, NOW + 20 + sv.DISTRIBUTION_LIMIT_SECONDS, "gen-2")
    assert len(ops.stopped) == 1, "続けて配布物の更新の交代は起きない"


def test_stop_request_keeps_the_distribution_record_across_restarts(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 10, "gen-2") == "stop"
    assert not ops.stopped and ops.started == ["orchestrator:0"], "停止要求では後任を起動しない"

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    assert again.state.distribution_first_at == NOW + 10
    _boundary(again, ops, NOW + 10 + sv.DISTRIBUTION_QUIET_SECONDS - 1, "gen-2")
    assert not ops.stopped
    _boundary(again, ops, NOW + 10 + sv.DISTRIBUTION_QUIET_SECONDS, "gen-2")
    assert ops.stopped == [orchestrator]


def test_repeated_failures_pause_and_then_retry_without_a_restart(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """停止の上限に達しても終わらず、休止の後に後任を起動する（2026-12-07 19:40の停止）。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    outcomes = []
    for index in range(sv.FAILURE_LIMIT):
        current = supervisor.state.orchestrator
        assert current is not None
        ops.status[current] = "failed"
        outcomes.append(supervisor.step(NOW + 10 + index, "gen-1"))
    assert outcomes == ["continue"] * sv.FAILURE_LIMIT, "上限に達しても止まらない"
    assert ops.stopped[0] == orchestrator
    stopped = json.loads((tmp_path / "supervisor" / "stopped.json").read_text(encoding="utf-8"))
    paused_at = NOW + 10 + sv.FAILURE_LIMIT - 1
    assert stopped["resume_at"] == paused_at + sv.FAILURE_PAUSE_SECONDS
    assert ops.notified and "まで休んでから再び試す" in ops.notified[-1]
    assert not supervisor.state.failures
    launched = list(ops.launches)

    restarted = sv.Supervisor(tmp_path / "supervisor", ops)
    assert restarted.step(paused_at + sv.FAILURE_PAUSE_SECONDS - 1, "gen-1") == "continue"
    assert ops.launches == launched, "休止の間は起動を試さない（スーパーバイザーを起動し直しても休止は続く）"

    assert restarted.step(paused_at + sv.FAILURE_PAUSE_SECONDS, "gen-1") == "continue"
    successor = restarted.state.orchestrator
    assert successor is not None and ops.status[successor] == "running", "休止の後に後任を起動する"
    assert restarted.state.failure_pause_until is None
    assert not (tmp_path / "supervisor" / "stopped.json").exists()


def test_launch_failures_pause_and_the_launch_succeeds_after_the_pause(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    for attempt in range(sv.FAILURE_LIMIT):
        ops.launch_results[f"orchestrator:{attempt}"] = "failed"
    for index in range(sv.FAILURE_LIMIT):
        assert supervisor.step(NOW + index, "gen-1") == "continue"
    assert supervisor.state.orchestrator is None and supervisor.state.failure_pause_until is not None
    resume = supervisor.state.failure_pause_until
    assert supervisor.step(resume, "gen-1") == "continue"
    assert supervisor.state.orchestrator == "orch-1", "休止の後の起動が成功する"


def test_stop_request_is_honored_during_the_failure_pause(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    for attempt in range(sv.FAILURE_LIMIT):
        ops.launch_results[f"orchestrator:{attempt}"] = "failed"
    for index in range(sv.FAILURE_LIMIT):
        supervisor.step(NOW + index, "gen-1")
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(NOW + 60, "gen-1") == "stop"
    assert not (tmp_path / "supervisor" / "stop.json").exists()


@pytest.mark.parametrize("after_reboot", ["interrupted", None])
def test_an_orchestrator_lost_to_a_reboot_is_replaced_by_the_restarted_supervisor(
    tmp_path: pathlib.Path, ops: FakeOps, after_reboot: str | None
) -> None:
    """再起動でオーケストレーターの会話が中断扱い（または不明）になっても後任を起動する。  pyfltr: allow-comment

    起動し直したスーパーバイザーが後任を起動する。
    """
    _, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = after_reboot
    restarted = sv.Supervisor(tmp_path / "supervisor", ops)
    assert restarted.step(NOW + 60, "gen-1") == "continue"
    successor = restarted.state.orchestrator
    assert successor is not None and successor != orchestrator
    assert ops.stopped == [orchestrator]


def test_usage_limit_failure_waits_for_the_reset_instead_of_rotating(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    resets = NOW + 3 * 3600
    ops.status[orchestrator] = "failed"
    ops.limits[orchestrator] = resets
    ops.end("worker-a")
    for offset in (10, 600, 3 * 3600 - 1):
        assert supervisor.step(NOW + offset, "gen-1") == "continue"
    assert ops.started == ["orchestrator:0"] and not ops.stopped, "解除まで後任を起動しない"
    assert not supervisor.state.failures, "利用上限の失敗は停止の回数に数えない"

    assert supervisor.step(resets, "gen-1") == "continue"
    successor = supervisor.state.orchestrator
    assert ops.stopped == [orchestrator] and successor not in (None, orchestrator)
    assert supervisor.state.orchestrators[-1]["reason"] == "利用上限の解除を待った後の再開"
    ops.status[successor] = "completed"
    supervisor.step(resets + 10, "gen-1")
    assert ops.sent[-1][0] == successor and "worker-a" in ops.sent[-1][1], "待つ間の項目は後任へ届く"


def test_usage_limit_without_a_reset_time_waits_the_default_interval_and_never_stops(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, _ = _started(tmp_path, ops)
    now = NOW
    for _ in range(sv.FAILURE_LIMIT + 1):
        current = supervisor.state.orchestrator
        assert current is not None
        ops.status[current] = "failed"
        ops.limits[current] = None
        now += 10
        assert supervisor.step(now, "gen-1") == "continue"
        assert supervisor.state.orchestrator == current
        now += sv.USAGE_LIMIT_WAIT_SECONDS
        assert supervisor.step(now, "gen-1") == "continue"
        assert supervisor.state.orchestrator != current
    assert not ops.notified and not (tmp_path / "supervisor" / "stopped.json").exists()


def test_stop_request_is_honored_while_waiting_for_the_usage_limit(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "failed"
    ops.limits[orchestrator] = None
    supervisor.step(NOW + 10, "gen-1")
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(NOW + 20, "gen-1") == "stop"
    assert ops.started == ["orchestrator:0"]


_RESET = datetime.datetime(2027, 1, 15, 8, tzinfo=datetime.UTC).timestamp()


@pytest.mark.parametrize(
    ("shown", "expected"),
    [
        pytest.param(
            {
                "status": "failed",
                "error": {
                    "message": "Claude usage limit reached",
                    "apiErrorStatus": 429,
                    "usageLimit": {"type": "seven_day", "resetsAt": "2027-01-15T08:00:00+00:00"},
                },
            },
            (True, _RESET),
            id="claude-weekly",
        ),
        pytest.param({"status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}, (True, None), id="codex"),
        pytest.param(
            {"status": "failed", "api_error": {"type": "usage_limit", "resets_at": "2027-01-15T08:00:00+00:00"}},
            (True, _RESET),
            id="api-error",
        ),
        pytest.param({"status": "failed", "error": {"message": "process exited 1"}}, (False, None), id="other"),
        pytest.param({"status": "failed"}, (False, None), id="no-error"),
    ],
)
def test_usage_limit_is_read_from_the_shown_session(shown: dict[str, Any], expected: tuple[bool, float | None]) -> None:
    assert sv.usage_limit(shown) == expected


def test_user_message_and_quiet_period_wake_the_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 60, "gen-1")
    assert not ops.sent, "契機が無ければ起こさない"

    inbox = tmp_path / "supervisor" / "inbox"
    inbox.mkdir()
    (inbox / "1.json").write_text(json.dumps({"text": "lane-02を止めて"}), encoding="utf-8")
    supervisor.step(NOW + 70, "gen-1")
    assert "lane-02を止めて" in ops.sent[-1][1]
    assert not list(inbox.glob("*.json")), "送った伝言は送信済みへ移す"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 70 + periodic.JOBS[0].interval, "gen-1")
    assert "定期" in ops.sent[-1][1]


def _periodic_keys(text: str) -> list[str]:
    return re.findall(r"periodic-done (\S+)で記録する", text)


def test_periodic_jobs_come_due_while_worker_turn_ends_keep_waking(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """担当のturn終了が5分ごとに続き、30分の無変化が来なくても、定期の仕事は期日に伝言へ入る。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    interval = periodic.JOBS[0].interval
    for minute in range(5, 65, 5):
        ops.end(f"worker-{minute}")
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + minute * 60, "gen-1")
    texts = [text for _, text in ops.sent]
    assert len(texts) == 12, "担当の終了ごとに起こす"
    first_due = next(index for index, text in enumerate(texts) if _periodic_keys(text))
    assert (first_due + 1) * 5 * 60 >= interval and first_due * 5 * 60 < interval, (
        "最初のオーケストレーターの起動から30分で渡す"
    )
    assert _periodic_keys(texts[first_due]) == list(periodic.KEYS), "4種類の仕事を全て渡す"
    assert all(_periodic_keys(text) == list(periodic.KEYS) for text in texts[first_due:]), "記録が無ければ次の起こしでも渡す"


def test_recorded_periodic_job_waits_until_its_next_due_time(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    directory = tmp_path / "supervisor"
    interval = periodic.JOBS[0].interval
    due = NOW + interval
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    supervisor.step(due, "gen-1")
    assert _periodic_keys(ops.sent[-1][1]) == list(periodic.KEYS)
    assert "前回 記録なし" in ops.sent[-1][1]

    periodic.record(directory, orchestrator, ["alerts", "queue"], at=due + 60)
    ops.end("worker-b")
    ops.status[orchestrator] = "completed"
    supervisor.step(due + 120, "gen-1")
    assert _periodic_keys(ops.sent[-1][1]) == ["dotfiles-update", "publication"], (
        "記録した仕事は次の期日まで入れず、未記録の仕事は次の起こしでまた渡す"
    )

    ops.status[orchestrator] = "completed"
    supervisor.step(due + 180, "gen-1")
    supervisor.step(due + 60 + interval - 1, "gen-1")
    assert len(ops.sent) == 2, "届け済みで未記録の仕事だけでは、間隔の前に単独で起こし直さない"

    supervisor.step(due + 60 + interval, "gen-1")
    assert len(ops.sent) == 3, "記録から30分で単独でも起こす"
    assert _periodic_keys(ops.sent[-1][1]) == list(periodic.KEYS)
    assert f"前回 {sv._clock(due + 60)}" in ops.sent[-1][1]  # noqa: SLF001  # pylint: disable=protected-access


def test_periodic_records_are_written_only_by_the_current_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    directory = tmp_path / "supervisor"
    with pytest.raises(ValueError, match="現在のオーケストレーター"):
        periodic.record(directory, "someone-else", ["alerts"])
    with pytest.raises(ValueError, match="定期の仕事の名前"):
        periodic.record(directory, orchestrator, ["unknown"])
    assert periodic.read(directory) == {}
    (directory / periodic.FILE).write_text("{broken", encoding="utf-8")
    assert periodic.read(directory) == {}, "壊れた記録は無いものとして次の起こしで渡し直す"
    periodic.record(directory, orchestrator, ["alerts"], at=NOW)
    assert periodic.read(directory) == {"alerts": NOW}
    assert supervisor.state.orchestrator == orchestrator


def test_stop_request_ends_at_the_turn_boundary(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(NOW + 5, "gen-1") == "continue"
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 10, "gen-1") == "stop"


def _restarted(tmp_path: pathlib.Path, ops: FakeOps, now: float) -> sv.Supervisor:
    """kill -9の後の起動し直し。状態はファイルから読み直す。  pyfltr: allow-comment"""
    again = sv.Supervisor(tmp_path / "supervisor", ops)
    again.step(now, "gen-1")
    return again


@pytest.mark.parametrize("reply", ["reply_handoff_required", "reply_ambiguous"])
def test_an_undeliverable_message_goes_to_the_successor(tmp_path: pathlib.Path, ops: FakeOps, reply: str) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    inbox = tmp_path / "supervisor" / "inbox"
    inbox.mkdir()
    (inbox / "1.json").write_text(json.dumps({"text": "lane-02を止めて"}), encoding="utf-8")
    ops.status[orchestrator] = "completed"
    ops.replies = [reply]
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent and ops.stopped == [orchestrator], "届かないオーケストレーターは交代させる"

    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator)
    ops.status[successor] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert [session for session, _ in ops.sent] == [successor]
    assert "worker-a" in ops.sent[0][1] and "lane-02を止めて" in ops.sent[0][1]


def _ids(text: str) -> list[str]:
    return re.findall(r"^- \[([^\]]+)\]", text, flags=re.MULTILINE)


def test_a_crash_after_delivery_repeats_items_with_the_same_ids(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    inbox = tmp_path / "supervisor" / "inbox"
    inbox.mkdir()
    (inbox / "1.json").write_text(json.dumps({"text": "lane-02を止めて"}), encoding="utf-8")
    ops.status[orchestrator] = "completed"
    ops.crash_after = "send"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10, "gen-1")

    ops.status[orchestrator] = "completed"
    _restarted(tmp_path, ops, NOW + 20)
    first, second = (_ids(text) for _, text in ops.sent)
    assert first == second == ["end-1", "msg-1"], "失わず、重複は同じIDで届くのでオーケストレーターが無視できる"


def test_a_crash_before_moving_the_inbox_file_keeps_one_item(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    inbox = tmp_path / "supervisor" / "inbox"
    inbox.mkdir()
    for name in ("1", "2"):
        (inbox / f"{name}.json").write_text(json.dumps({"text": f"指示{name}"}), encoding="utf-8")
    moved: list[str] = []

    def move(source: pathlib.Path, target: pathlib.Path) -> None:
        if moved:
            raise Crash("移動の途中")
        moved.append(source.name)
        source.rename(target)

    monkeypatch.setattr(sv.shutil, "move", move)
    with pytest.raises(Crash):
        supervisor.step(NOW + 5, "gen-1")
    monkeypatch.undo()

    ops.status[orchestrator] = "completed"
    _restarted(tmp_path, ops, NOW + 10)
    assert [_ids(text) for _, text in ops.sent] == [["msg-1", "msg-2"]]
    assert not list(inbox.glob("*.json"))


def test_items_accepted_before_a_crash_reach_the_successor_with_the_same_ids(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.crash_after = "send"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10, "gen-1")
    (tmp_path / "supervisor" / "handoff.json").write_text(json.dumps({"session_id": orchestrator}), encoding="utf-8")

    ops.status[orchestrator] = "completed"
    again = _restarted(tmp_path, ops, NOW + 20)
    successor = again.state.orchestrator
    assert successor not in (None, orchestrator)
    ops.status[successor] = "completed"
    again.step(NOW + 30, "gen-1")
    assert [(session, _ids(text)) for session, text in ops.sent] == [
        (orchestrator, ["end-1"]),
        (successor, ["end-1"]),
    ], "前任が処理済みでも同じIDで届き、後任は引き継ぎの処理済みIDで無視できる"


def test_an_unknown_launch_times_out_and_a_late_orchestrator_is_stopped(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    ops.launch_results["orchestrator:0"] = "unknown"
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    again = _restarted(tmp_path, ops, NOW + sv.LAUNCH_TIMEOUT_SECONDS - 1)
    assert again.state.orchestrator is None, "期限までは同じ要求を照会する"

    again.step(NOW + sv.LAUNCH_TIMEOUT_SECONDS, "gen-1")
    again.step(NOW + sv.LAUNCH_TIMEOUT_SECONDS + 1, "gen-1")
    current = again.state.orchestrator
    assert current is not None and ops.launches[-1] == "orchestrator:1"

    ops.launch_results["orchestrator:0"] = "late-orchestrator"
    ops.status["late-orchestrator"] = "running"
    again.step(NOW + sv.LAUNCH_TIMEOUT_SECONDS + 10, "gen-1")
    assert ops.stopped == ["late-orchestrator"] and again.state.orchestrator == current
    assert not again.state.abandoned


def test_a_failed_launch_is_retried_with_a_new_request(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    ops.launch_results["orchestrator:0"] = "failed"
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(NOW, "gen-1") == "continue"
    assert supervisor.state.orchestrator is None

    again = _restarted(tmp_path, ops, NOW + 10)
    assert again.state.orchestrator is not None, "失敗が確定した要求は新しい要求IDで起動し直す"
    assert ops.launches == ["orchestrator:0", "orchestrator:1"]


def test_a_crash_while_rotating_keeps_the_handoff_request(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    note = tmp_path / "supervisor" / "handoffs" / f"{orchestrator}.md"
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": orchestrator, "note": str(note)}), encoding="utf-8"
    )
    ops.status[orchestrator] = "completed"
    ops.crash_after = "start"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10, "gen-1")

    again = _restarted(tmp_path, ops, NOW + 20)
    successor = again.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator]
    ops.status[successor] = "completed"
    again.step(NOW + 30, "gen-1")
    assert str(note) in ops.sent[-1][1], "後任へ引き継ぎの所在が届く"
    assert not (tmp_path / "supervisor" / "handoff.json").exists()


def test_worker_ends_survive_journal_compaction_during_a_long_turn(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 5, "gen-1")
    ops.compact()
    ops.end("worker-b")

    again = _restarted(tmp_path, ops, NOW + 6)
    ops.status[orchestrator] = "completed"
    again.step(NOW + 10, "gen-1")
    text = ops.sent[-1][1]
    assert "worker-a" in text and "worker-b" in text
    kept = [line.rsplit("本文 ", 1)[1] for line in text.splitlines() if "worker-a" in line]
    assert pathlib.Path(kept[0]).read_text(encoding="utf-8") == "worker-aの報告", "畳まれた後も本文を読める"


def test_lines_compacted_before_ingestion_are_reported(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 5, "gen-1")
    ops.end("worker-b")
    ops.end("worker-c")
    ops.entries = ops.entries[-1:]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    text = ops.sent[-1][1]
    assert "1件を読めなかった" in text and "worker-c" in text


def test_a_crash_right_after_adoption_keeps_the_generation_index(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-2")
    ops.status[orchestrator] = "completed"
    ops.crash_after = "stop"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10 + sv.DISTRIBUTION_QUIET_SECONDS, "gen-2")

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    state = json.loads((tmp_path / "supervisor" / "state.json").read_text(encoding="utf-8"))
    assert [record["session_id"] for record in state["orchestrators"]] == [orchestrator, again.state.orchestrator]
    assert state["orchestrators"][-1]["predecessor"] == orchestrator, "採用と世代の一覧は同じ1回の保存に入る"


def _window(sequence: int, *, events: int, cpu: float | None) -> service_load.Window:
    """5分の区間。稼働担当2で、CPUだけを変える（注意線はCPU 30+0.01×イベント数秒程度）。  pyfltr: allow-comment"""
    started = NOW - 3000 + 300 * sequence
    return service_load.Window(
        sequence=sequence,
        started_at=started,
        ended_at=started + 300,
        elapsed_seconds=300.0,
        cpu_seconds=cpu,
        io_source="linux_syscalls" if cpu is not None else None,
        read_count=None if cpu is None else 100,
        write_count=None if cpu is None else 10,
        read_bytes=None if cpu is None else 1024,
        write_bytes=None if cpu is None else 1024,
        active_agents_peak=2,
        events=events,
    )


def _snapshot(*windows: service_load.Window, process: str = "100:1") -> service_load.Snapshot:
    return service_load.Snapshot(schema_version=1, generation="gen-a", process=process, windows=list(windows))


def _load_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if "agents_serverの負荷" in line]


def test_excessive_service_load_rides_the_next_wake_once(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.load = _snapshot(
        _window(1, events=10, cpu=1.0),  # 正常  # pyfltr: allow-comment
        _window(2, events=0, cpu=0.5),  # 0イベントで正常  # pyfltr: allow-comment
        _window(3, events=0, cpu=200.0),  # 0イベントで過大  # pyfltr: allow-comment
        _window(4, events=10, cpu=None),  # 未計測  # pyfltr: allow-comment
        _window(5, events=100, cpu=300.0),  # 過大  # pyfltr: allow-comment
    )
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent, "負荷の告知だけではオーケストレーターを起こさない"
    assert ops.load_reads == 0, "起こさない点検では負荷を読まない"

    ops.end("worker-a")
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1
    lines = _load_lines(ops.sent[0][1])
    assert len(lines) == 1
    assert "区間が2件" in lines[0]
    assert "0イベントで過大" not in lines[0] and "区間5" in lines[0], "最新の過大区間を示す"
    assert "--first 3 --last 5" in lines[0]

    ops.status[orchestrator] = "completed"
    ops.end("worker-b")
    supervisor.step(NOW + 30, "gen-1")
    assert not _load_lines(ops.sent[1][1]), "同じ区間を二度知らせない"

    ops.load = _snapshot(_window(6, events=10, cpu=1.0), _window(7, events=10, cpu=None))
    ops.status[orchestrator] = "completed"
    ops.end("worker-c")
    supervisor.step(NOW + 40, "gen-1")
    assert not _load_lines(ops.sent[2][1]), "正常と未計測の区間は知らせない"


def test_service_load_notice_survives_failed_delivery_and_restart(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.load = _snapshot(_window(1, events=0, cpu=200.0))
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    ops.replies = ["timeout"]
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    again.step(NOW + 20, "gen-1")
    assert len(_load_lines(ops.sent[0][1])) == 1, "配送が確定しなかった告知は送り直す"

    ops.load = _snapshot(_window(1, events=0, cpu=200.0), process="200:2")
    ops.status[orchestrator] = "completed"
    ops.end("worker-b")
    again.step(NOW + 30, "gen-1")
    assert len(_load_lines(ops.sent[1][1])) == 1, "サービスが起動し直した後の過大な区間は別の告知になる"

    ops.load = None
    ops.status[orchestrator] = "completed"
    ops.end("worker-c")
    again.step(NOW + 40, "gen-1")
    assert not _load_lines(ops.sent[2][1]), "負荷を読めない時は知らせない"
