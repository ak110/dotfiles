"""監督が統括を起こし、交代させ、止まる振る舞い。外部（agents_server）は偽物の操作で置き換える。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

import pytest

from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._common import service_load

NOW = 1_800_000_000.0


class Crash(Exception):
    """監督のプロセスがこの時点でkill -9された。  pyfltr: allow-comment"""


class FakeOps:
    """agents_serverの偽物。  pyfltr: allow-comment"""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.tmp_path = tmp_path
        self.status: dict[str, str | None] = {}
        self.tokens: dict[str, float] = {}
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
        self.load: service_load.Snapshot | None = None
        self.load_reads = 0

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
        return sv.SessionInfo(self.status.get(session_id), self.tokens.get(session_id), 1_000_000)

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

    def read_service_load(self) -> service_load.Snapshot | None:
        self.load_reads += 1
        return self.load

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


def test_distribution_update_rotates_the_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-2")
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
    ops.crash_after = "stop"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10, "gen-2")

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
    assert not ops.sent, "負荷の告知だけでは統括を起こさない"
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
