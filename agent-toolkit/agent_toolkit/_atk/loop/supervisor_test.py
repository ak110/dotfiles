"""監督が統括を起こし、交代させ、止まる振る舞い。外部（agents_server）は偽物の操作で置き換える。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import json
import pathlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

import pytest

from agent_toolkit._atk.loop import supervisor as sv

NOW = 1_800_000_000.0


class Crash(Exception):
    """監督のプロセスがこの時点でkill -9された。  pyfltr: allow-comment"""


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

    def notify(self, title: str) -> None:
        self.notified.append(title)

    def end(self, session: str, status: str = "completed") -> None:
        self.seq += 1
        body = self.tmp_path / "results" / f"{session}-{self.seq}.md"
        body.parent.mkdir(exist_ok=True)
        body.write_text(f"{session}の報告", encoding="utf-8")
        self.entries.append(
            {"seq": self.seq, "row": {"session_id": session, "status": status, "agent_message_path": str(body)}}
        )

    def compact(self) -> None:
        """待機記録が古い行を畳み、回収済みの本文も消えた。  pyfltr: allow-comment"""
        for entry in self.entries:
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

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.status[orchestrator] = "completed"
    again.step(NOW + 20, "gen-1")
    assert [text.count("担当 worker-") for _, text in ops.sent] == [1, 1]
    assert "worker-b" in ops.sent[1][1]
    assert ops.started == ["orchestrator:0"], "起動し直しで統括を二重に起動しない"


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
    ops.tokens[orchestrator] = sv.HANDOFF_TOKENS + 1
    for index in range(2):
        ops.end(f"worker-{index}")
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 10 + index, "gen-1")
    assert ["handoff --file" in text for _, text in ops.sent] == [True, False]
    assert not ops.stopped, "目安を超えただけでは交代させない"

    ops.tokens[orchestrator] = sv.CEILING_TOKENS + 1
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 30, "gen-1")
    assert ops.stopped == [orchestrator]


def _boundary(supervisor: sv.Supervisor, ops: FakeOps, now: float, distribution: str) -> None:
    """統括のturnが終わった区切りで点検する。  pyfltr: allow-comment"""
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
        ops.tokens[orchestrator] = sv.CEILING_TOKENS + 1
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
    assert ops.stopped[0] == orchestrator
    assert ops.notified and (tmp_path / "supervisor" / "stopped.json").exists()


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
    supervisor.step(NOW + 70 + sv.IDLE_WAKE_SECONDS, "gen-1")
    assert "定期" in ops.sent[-1][1]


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
    assert not ops.sent and ops.stopped == [orchestrator], "届かない統括は交代させる"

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
    assert first == second == ["end-1", "msg-1"], "失わず、重複は同じIDで届くので統括が無視できる"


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
