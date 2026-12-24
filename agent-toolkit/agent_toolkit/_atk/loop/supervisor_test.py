"""スーパーバイザーがオーケストレーターを起こし、交代させ、止まる振る舞い。  pyfltr: allow-comment

外部（agents_server）は偽物の操作で置き換える。
"""

from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import pytest

from agent_toolkit._atk import lane_report
from agent_toolkit._atk.loop import periodic, supervisor_lines, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop_state import place_status
from agent_toolkit._common import context_policy, quota_failure
from agent_toolkit._testing.message_box_support import boxed, put

NOW = 1_800_000_000.0
ROUTINE = "担当の報告"
"""正常に終わった担当の返却の本文。単独では起こさず、期限まで他の契機を待つ。  pyfltr: allow-comment"""


class Crash(BaseException):
    """スーパーバイザーのプロセスがこの時点でkill -9された。  pyfltr: allow-comment"""


class FakeOps:
    """agents_serverの偽物。  pyfltr: allow-comment"""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.tmp_path = tmp_path
        self.status: dict[str, str | None] = {}
        self.tokens: dict[str, float] = {}
        self.quota: dict[str, quota_failure.Failure] = {}
        self.errors: dict[str, str] = {}
        """照会で利用上限・残高不足の失敗と判定される会話と、その判定（`supervisor_records.quota`の値）。

        pyfltr: allow-comment
        """
        self.connections: dict[str, tuple[str, str]] = {}
        """会話が使ったengineと接続の種別。  pyfltr: allow-comment"""
        self.unauthenticated: set[str] = set()
        """認証の失敗で終わったと照会で分かる会話。  pyfltr: allow-comment"""
        self.arguments: list[dict[str, Any]] = []
        """起動のたびに渡した引数。  pyfltr: allow-comment"""
        self.server_start: Callable[[str, supervisor_records.LaunchArguments], supervisor_records.Launch | None] | None = None
        """起動の結果を返す偽物の外の処理（実際のagents_serverを通す試験が使う）。Noneを返すと従来の偽物で起動する。

        pyfltr: allow-comment
        """
        self.entries: list[dict[str, Any]] = []
        self.seq = 0
        self.sent: list[tuple[str, str]] = []
        self.replies: list[str] = []
        """次から足す伝言の結果。`Delivery`の値か、足せない`refused`、渡ったのに応答を失う`lost`。省けばすぐに渡る。

        pyfltr: allow-comment
        """
        self.wakes: list[tuple[str, str, str]] = []
        """足した伝言の宛先・配送ID・本文。  pyfltr: allow-comment"""
        self.rows: dict[str, supervisor_records.Delivery] = {}
        self.writers: set[str] = set()
        """前の版で動いていて、会話を替えられない担当。  pyfltr: allow-comment"""
        self.launches: list[str] = []
        self.launch_results: dict[str, str] = {}
        self.taken: set[str] = set()
        """担当のプロセスが引き受けた、結果の決まっていない起動。  pyfltr: allow-comment"""
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.replaced: list[str | None] = []
        """起動の照会ごとの、会話を替える担当。新しい担当を起動する時はNone。  pyfltr: allow-comment"""
        self.conversations: dict[str, str] = {}
        self.notified: list[str] = []
        self.crash_after: str | None = None
        self.counter = 0
        self.lanes: set[str] | None = set()
        self.pressed = False
        self.recovered = False
        self.recovery_checks: list[tuple[str | None, float]] = []
        self.publishing = True
        self.commands: list[tuple[str, float]] = []
        """動かした定期の仕事のコマンドと、渡した前回の実施の時刻。  pyfltr: allow-comment"""
        self.stopped_commands: list[str] = []
        self.results: dict[str, supervisor_records.CommandResult | supervisor_records.CommandState] = {}
        """仕事ごとのコマンドの結果。省いた仕事は、渡すものがなく終わる。  pyfltr: allow-comment"""
        self.unresumable: set[str] = set()
        """照会では終了と示されたが、送信では再開できない会話。  pyfltr: allow-comment"""
        self.released: set[str] = set()
        """照会では不明だが、管理サービスの手元の記録から送信で再開できる会話。  pyfltr: allow-comment"""
        self.contracts: list[str] = []
        """起動のたびに、起動する会話へ渡した作業契約の本文。  pyfltr: allow-comment"""
        self.turn_started: dict[str, str] = {}
        self.remains = supervisor_records.Remains(0)
        self.disabled: list[list[str]] = []
        """サービスを無効にした時点の、止めた会話。  pyfltr: allow-comment"""
        self.disable_failure: str | None = None
        self.held: set[str] = set()
        """モデルのturnは終わり、バックグラウンドの処理を待って結果を保留している会話。  pyfltr: allow-comment"""

    def _crash(self, point: str) -> None:
        if self.crash_after == point:
            self.crash_after = None
            raise Crash(point)

    def start(
        self, key: str, arguments: supervisor_records.LaunchArguments, replaces: str | None = None
    ) -> supervisor_records.Launch:
        if replaces is not None and replaces in self.unresumable | self.writers and self.status.get(replaces) is not None:
            # 会話を替えられない前任は、破棄してから新しい担当を始める。  # pyfltr: allow-comment
            self.stop(replaces)
        if self.status.get(replaces or "") is None:
            replaces = None
        self.replaced.append(replaces)
        self.launches.append(key)
        self.arguments.append(dict(arguments))
        self.contracts.append(pathlib.Path(arguments["whole_contract_path"]).read_text(encoding="utf-8"))
        if self.server_start is not None and (served := self.server_start(key, arguments)) is not None:
            if served.state == "started" and served.session_id:
                self.started.append(key)
                self.status.setdefault(served.session_id, "running")
            return served
        if (state := self.launch_results.get(key)) in ("failed", "pending"):
            return supervisor_records.Launch(state, detail="起動の結果")
        if key not in self.started and key not in self.launch_results:
            self.started.append(key)
            self.counter += 1
            session = replaces or f"orch-{self.counter}"
            self.status[session] = "running"
            for observed in (self.quota, self.errors, self.tokens, self.connections):
                observed.pop(session, None)
            self.held.discard(session)
            self.unauthenticated.discard(session)
            self.launch_results[key] = session
            for target, delivery_id, text in self.wakes:
                if target == replaces and self.rows[delivery_id] == supervisor_records.Delivery.WAITING:
                    self.rows[delivery_id] = supervisor_records.Delivery.ACCEPTED
                    self.sent.append((session, text))
            self.conversations[key] = f"conversation-{self.counter}"
        self._crash("start")
        return supervisor_records.Launch("started", self.launch_results[key], self.conversations.get(key))

    def stop(self, session_id: str) -> None:
        self.stopped.append(session_id)
        self.status[session_id] = None
        for target, delivery_id, _text in self.wakes:
            if target == session_id and self.rows[delivery_id] == supervisor_records.Delivery.WAITING:
                self.rows[delivery_id] = supervisor_records.Delivery.NOT_DELIVERED
        self._crash("stop")

    def info(self, session_id: str) -> sv.SessionInfo:
        return sv.SessionInfo(
            self.status.get(session_id),
            self.tokens.get(session_id),
            1_000_000,
            self.quota.get(session_id),
            self.turn_started.get(session_id),
            session_id in self.held,
            *self.connections.get(session_id, (None, None)),
            session_id in self.unauthenticated,
            self.errors.get(session_id, ""),
        )

    def deliver(self, session_id: str, delivery_id: str, text: str | None) -> supervisor_records.Delivery:
        if (state := self.rows.get(delivery_id)) is not None:
            return state
        if text is None:
            return supervisor_records.Delivery.NOT_DELIVERED
        if session_id in self.unresumable or (self.status.get(session_id) is None and session_id not in self.released):
            return supervisor_records.Delivery.GONE
        reply = self.replies.pop(0) if self.replies else "accepted"
        if reply == "refused":
            raise OSError("担当のDBを読み書きできない")
        self.wakes.append((session_id, delivery_id, text))
        self.rows[delivery_id] = supervisor_records.Delivery.WAITING
        self.settle(supervisor_records.Delivery("accepted" if reply == "lost" else reply))
        self._crash("deliver")
        if reply == "lost":
            raise OSError("担当のDBの応答がない")
        return self.rows[delivery_id]

    def settle(self, state: supervisor_records.Delivery) -> None:
        """最後に足した伝言の結果を決める。渡ったら、会話は次のturnを始める。  pyfltr: allow-comment"""
        session_id, delivery_id, text = self.wakes[-1]
        self.rows[delivery_id] = state
        if state == supervisor_records.Delivery.ACCEPTED:
            self.sent.append((session_id, text))
            self.status[session_id] = "running"
            self.turn_started[session_id] = f"turn-{len(self.sent)}"

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return list(self.entries)

    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        self.notified.append(title)
        return f"question-{len(self.notified)}.md"

    def close_failure(self, proposal: str, name: str | None) -> None:
        pass

    def _supervisor_id(self) -> str:
        return json.loads((self.tmp_path / "supervisor" / "state.json").read_text(encoding="utf-8"))["supervisor_id"]

    def registered_lanes(self) -> set[str] | None:
        return None if self.lanes is None else set(self.lanes)

    def audit_remotes(self) -> list[place_status.RemoteState]:
        return []

    def quota_pressed(self, now: float) -> bool:
        return self.pressed

    def claude_recovered(self, limit_type: str | None, since: float) -> bool:
        self.recovery_checks.append((limit_type, since))
        return self.recovered

    def publishing_place(self) -> bool:
        return self.publishing

    def start_command(self, ident: str, key: str, since: float) -> None:
        self.commands.append((key, since))
        self._crash("command")

    def command_result(self, ident: str) -> supervisor_records.CommandResult | supervisor_records.CommandState:
        return self.results.get(ident.rpartition("-")[0], supervisor_records.CommandResult(False))

    def stop_command(self, ident: str) -> None:
        self.stopped_commands.append(ident)

    def launch_status(self, key: str) -> supervisor_records.Launch:
        if key not in self.launch_results:
            return supervisor_records.Launch("failed")
        return supervisor_records.Launch("started", self.launch_results[key])

    def withdraw(self, key: str, reason: str) -> bool:
        if self.launch_results.get(key, "pending") != "pending" or key in self.taken:
            return False
        self.launch_results[key] = "failed"
        return True

    def retire(self, key: str) -> None:
        if not self.withdraw(key, "") and self.launch_results[key] in self.status:
            self.stop(self.launch_results[key])

    def drain_remains(self) -> supervisor_records.Remains:
        return self.remains

    def disable_service(self) -> str | None:
        self.disabled.append(list(self.stopped))
        return self.disable_failure

    def end(
        self,
        session: str,
        status: str = "completed",
        recipient: str | None = None,
        next_action: str | None = None,
        text: str | None = None,
    ) -> None:
        """`session`のturn終了を`recipient`（省略時はスーパーバイザー）の待機が案内した行。

        本文を省くと、届いたらすぐに起こす終了（続行できない区分の返却）にする。急がない終了は`ROUTINE`を本文に渡す。
        pyfltr: allow-comment
        """
        self.seq += 1
        body = self.tmp_path / "results" / f"{session}-{self.seq}.md"
        body.parent.mkdir(exist_ok=True)
        body.write_text(text or f"続行できない区分: {session}の報告", encoding="utf-8")
        self.entries.append(
            {
                "seq": self.seq,
                "keys": [f"end:{session}:{self.seq}:turn-{self.seq}"],
                "recipient": recipient or self._supervisor_id(),
                "row": {"session_id": session, "status": status, "agent_message_path": str(body)}
                | ({"next_action": next_action} if next_action else {}),
            }
        )

    def notice(self, session: str, recipient: str | None = None, text: str | None = None) -> None:
        """`session`の通知を`recipient`（省略時はスーパーバイザー）の待機が案内した行。  pyfltr: allow-comment"""
        self.seq += 1
        body = self.tmp_path / "results" / f"{session}.notices-{self.seq}.md"
        body.parent.mkdir(exist_ok=True)
        body.write_text(text or f"{session}の通知", encoding="utf-8")
        self.entries.append(
            {
                "seq": self.seq,
                "keys": [f"notice:{session}:notice-{self.seq}"],
                "recipient": recipient or self._supervisor_id(),
                "row": {"session_id": session, "status": "running", "notice_path": str(body)},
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


def _ids(text: str) -> list[str]:
    return re.findall(r"^- \[([^\]]+)\]", text, flags=re.MULTILINE)


_EFFICIENCY_SECONDS = next(job.interval for job in periodic.JOBS if job.key == "efficiency")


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
    ops.replies = ["refused"]
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent and supervisor.state.ingested == 51, "受け取らない行も読み位置は進める"
    supervisor.step(NOW + 15, "gen-1")
    expected = ["end-3", "end-5", "notice-9", "notice-17", "end-20"]
    assert [_ids(text) for _, text in ops.sent] == [expected], "確定未配送の項目は同じIDで送り直す"

    ops.notice("fixer-52", recipient="lane-worker")
    ops.end("reviewer-53", recipient="lane-worker")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1, "スーパーバイザー宛てでない行だけでは起こさない"
    assert supervisor.state.ingested == 53


def test_notice_from_running_publisher_reaches_the_orchestrator_with_its_body(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """公開担当がturnの途中で送ったCI失敗の通知を、担当の終了を待たずに本文ごと届ける。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    text = "CIのjobが失敗した: run 123 job pytest (3.15, 2/3)、失敗した試験 pkg/x_test.py::test_a、ログ /tmp/job-9.log"
    ops.notice("publisher", text=text)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1
    sent = ops.sent[0][1]
    assert _ids(sent) == ["notice-1"]
    assert "担当 publisher がturnの途中で通知を送った" in sent
    path = re.search(r"本文 (\S+)", sent)
    assert path is not None and pathlib.Path(path[1]).read_text(encoding="utf-8") == text
    assert not any(item.get("session") == "publisher" and "status" in item for item in supervisor.state.pending)


def test_a_lane_report_saved_mid_turn_wakes_the_orchestrator_once_with_its_path(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """turnの途中で保存した相の報告は、実行中のオーケストレーターへも配送の期限の内に1回だけ届く。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    report = lane_report.LaneReport.model_validate(
        {"lane_id": "lane-01", "phase": "plan_ready", "head": "0" * 40, "summary": "計画", "wis": ("w.md",)}
    )
    saved = tmp_path / "reports" / "lane-01-1-plan_ready.json"
    ops.notice("lane-worker", text=lane_report.report_notice_body(report, saved))
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent, "実行中のturnへは期限前に割り込まない"
    supervisor.step(NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert len(ops.sent) == 1
    body = re.search(r"本文 (\S+)", ops.sent[0][1])
    assert body is not None and str(saved) in pathlib.Path(body[1]).read_text(encoding="utf-8")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20 + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert len(ops.sent) == 1, "同じ報告で2回目の起こしを送らない"


def test_notice_collected_with_the_end_is_delivered_once_with_both_bodies(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """公開担当の終了と通知が同じ待機の行で回収されても、通知の本文を終了の項目で1回だけ届ける。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    notice = tmp_path / "publisher.notices.md"
    notice.write_text("後発のjob lint が失敗した", encoding="utf-8")
    report = tmp_path / "publisher.md"
    report.write_text("CI修正待ち", encoding="utf-8")
    ops.seq = 1
    ops.entries.append(
        {
            "seq": 1,
            "keys": ["end:publisher:1:turn-1", "notice:publisher:n-1"],
            "recipient": supervisor.supervisor_id,
            "row": {
                "session_id": "publisher",
                "status": "completed",
                "agent_message_path": str(report),
                "notice_path": str(notice),
            },
        }
    )
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1
    sent = ops.sent[0][1]
    assert _ids(sent) == ["end-1"], "終了と通知を別の項目に重ねない"
    assert "返却に無い事項" in sent and "後発のjob lint が失敗した" in sent, "全文を載せた通知は開かせずに処置させる"
    assert "通知のファイルも読み" not in sent
    paths = re.findall(r"(?:本文|同じ回収で届いた通知（返却の本文とは別）:) (\S+)", sent)
    assert [pathlib.Path(path).read_text(encoding="utf-8") for path in paths] == ["CI修正待ち", "後発のjob lint が失敗した"]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1


def test_failed_end_with_an_empty_body_carries_only_its_own_delivery_diagnostic(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """本文が空の失敗でも、その担当の配送判断の診断だけを終了の項目で届け、他の会話の診断を混ぜない。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    empty = tmp_path / "worker.md"
    empty.write_text("", encoding="utf-8")
    diagnostics = {
        "worker": {"exceptionType": "RequestNotSentError", "requestNotSent": True},
        "reviewer": {"exceptionType": "AppServerError", "codexErrorInfo": "other"},
    }
    for seq, (session, recipient) in enumerate((("worker", supervisor.supervisor_id), ("reviewer", "lane-worker")), 1):
        ops.seq = seq
        ops.entries.append(
            {
                "seq": seq,
                "keys": [f"end:{session}:2:turn-2"],
                "recipient": recipient,
                "row": {
                    "session_id": session,
                    "status": "failed",
                    "agent_message_path": str(empty),
                    "delivery_diagnostic": diagnostics[session],
                },
            }
        )
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1
    sent = ops.sent[0][1]
    assert _ids(sent) == ["end-1"]
    assert (
        '失敗の診断（同じ追送を再送してよいかの判断に使う）: {"exceptionType": "RequestNotSentError", "requestNotSent": true}'
        in sent
    )
    assert "codexErrorInfo" not in sent


def test_rows_other_than_turn_ends_only_advance_the_read_position(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """スーパーバイザー宛てでも、API再試行の通知など終了でない行では起こさない。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    recipient = supervisor.supervisor_id
    ops.seq = 1
    ops.entries += [
        {
            "seq": 1,
            "keys": ["api-retry:worker:2026-12-06T00:00:00Z"],
            "recipient": recipient,
            "row": {"session_id": "worker", "status": "running"},
        },
    ]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent and not supervisor.state.pending
    assert supervisor.state.ingested == 1


def test_turn_ends_with_notices_are_kept(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    recipient = supervisor.supervisor_id
    ops.seq = 2
    ops.entries += [
        {
            "seq": 1,
            "keys": ["end:worker-a:4:turn-4", "notice:worker-a:n-1"],
            "recipient": recipient,
            "row": {"session_id": "worker-a", "status": "completed", "notice_path": str(tmp_path / "notices.md")},
        },
        {
            "seq": 2,
            "keys": ["end:worker-b:2:turn-2"],
            "recipient": recipient,
            "row": {"session_id": "worker-b", "status": "failed"},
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


def test_a_definitely_undelivered_wake_is_retried(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = ["refused"]
    supervisor.step(NOW + 10, "gen-1")
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1]


def test_handoff_request_rotates_at_the_turn_boundary(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    note = tmp_path / "supervisor" / "handoffs" / f"{orchestrator}.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("lane-02はCI待ち", encoding="utf-8")
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": orchestrator, "note": str(note)}), encoding="utf-8"
    )
    supervisor.step(NOW + 5, "gen-1")
    assert not ops.stopped, "turnの実行中は交代しない"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.generation == 2 and not ops.stopped
    successor = supervisor.state.orchestrator
    assert successor == orchestrator and supervisor.state.generation == 2

    prompt = ops.arguments[-1]["prompt"]
    assert f"前任 {orchestrator} から交代した" in prompt and "lane-02はCI待ち" in prompt and str(note) in prompt
    assert "improvement-intake -- list" in prompt

    ops.status[successor] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert not ops.sent, "引き継ぎは起動の依頼で渡したので、交代の知らせだけでは起こさない"
    ops.end("worker-a")
    supervisor.step(NOW + 30, "gen-1")
    session, text = ops.sent[-1]
    assert session == successor and "worker-a" in text and str(note) not in text, "引き継ぎは重ねて渡さない"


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
    ops.tokens[orchestrator] = context_policy.ORCHESTRATOR_BOUNDARY_TOKENS
    ops.end("worker-at-boundary")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 5, "gen-1")
    assert "handoff --file" not in ops.sent[-1][1], "境界ちょうどでは知らせない"

    ops.tokens[orchestrator] = context_policy.ORCHESTRATOR_BOUNDARY_TOKENS + 1
    for index in range(2):
        ops.end(f"worker-{index}")
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 10 + index, "gen-1")
    assert ["handoff --file" in text for _, text in ops.sent] == [False, True, False]
    assert not ops.stopped, "目安を超えただけでは交代させない"

    ops.tokens[orchestrator] = context_policy.ROTATION_CEILING_TOKENS
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 30, "gen-1")
    assert supervisor.state.generation == 2 and not ops.stopped
    assert context_policy.ROTATION_CEILING_TOKENS < context_policy.HOST_FALLBACK_TOKENS, "ホストの強制圧縮より先に交代させる"


def test_codex_orchestrator_rotates_before_the_long_context_price(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.connections[orchestrator] = ("codex", "subscription")
    ops.tokens[orchestrator] = context_policy.CODEX_BOUNDARY_TOKENS + 1
    ops.end("worker")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 5, "gen-1")
    assert "handoff --file" in ops.sent[-1][1] and str(context_policy.CODEX_BOUNDARY_TOKENS) in ops.sent[-1][1]
    assert not ops.stopped

    ops.tokens[orchestrator] = context_policy.CODEX_ROTATION_CEILING_TOKENS
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 30, "gen-1")
    assert supervisor.state.generation == 2 and not ops.stopped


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
    base = NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS
    _boundary(supervisor, ops, base + 10, "gen-2")
    assert not ops.stopped, "最初に不一致を見た区切りでは交代しない"
    for index, minute in enumerate((3, 6), start=3):
        _boundary(supervisor, ops, base + 10 + minute * 60, f"gen-{index}")
    last_change = base + 10 + 6 * 60
    _boundary(supervisor, ops, last_change + sv.DISTRIBUTION_QUIET_SECONDS - 1, "gen-4")
    assert not ops.stopped, "最後の変化から静かになるまで交代しない"
    _boundary(supervisor, ops, last_change + sv.DISTRIBUTION_QUIET_SECONDS, "gen-4")
    assert supervisor.state.generation == 2 and not ops.stopped
    assert _rotations(supervisor) == ["配布物の更新"]
    assert supervisor.state.distribution == "gen-4" and supervisor.state.distribution_seen is None
    _boundary(supervisor, ops, last_change + 2 * sv.DISTRIBUTION_QUIET_SECONDS, "gen-4")
    assert _rotations(supervisor) == ["配布物の更新"], "採用した後は交代しない"


def test_distribution_updates_that_never_settle_rotate_after_the_limit(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    first = NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS + 10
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
    assert supervisor.state.generation == 2 and supervisor.state.distribution == latest
    _boundary(supervisor, ops, now + 120, f"gen-{index + 1}")
    assert supervisor.state.generation == 2, "続く変化は新しい不一致として扱う"


def test_distribution_update_waits_for_minimum_generation_age(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    _boundary(supervisor, ops, NOW + 10, "gen-2")
    _boundary(supervisor, ops, NOW + 10 + sv.DISTRIBUTION_LIMIT_SECONDS, "gen-2")
    assert not ops.stopped, "上限を過ぎても最小稼働時間に達するまでは交代しない"
    _boundary(supervisor, ops, NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS - 60, "gen-2")
    assert not ops.stopped, "119分では交代しない"
    _boundary(supervisor, ops, NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS - 1, "gen-2")
    assert not ops.stopped, "最小稼働時間の1秒前では交代しない"
    _boundary(supervisor, ops, NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS, "gen-2")
    assert supervisor.state.generation == 2 and not ops.stopped
    assert _rotations(supervisor) == ["配布物の更新"]
    assert supervisor.state.distribution == "gen-2" and supervisor.state.distribution_seen is None


def test_distribution_update_near_minimum_age_still_waits_for_quiet(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    near = NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS - 300
    _boundary(supervisor, ops, near, "gen-2")
    _boundary(supervisor, ops, NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS, "gen-2")
    assert not ops.stopped, "最小稼働時間に達しても最後の変化から静かになるまで交代しない"
    _boundary(supervisor, ops, near + sv.DISTRIBUTION_QUIET_SECONDS, "gen-2")
    assert supervisor.state.generation == 2 and not ops.stopped
    assert _rotations(supervisor) == ["配布物の更新"]


def test_distribution_back_to_the_adopted_value_clears_the_record(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    base = NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS
    _boundary(supervisor, ops, base + 10, "gen-2")
    _boundary(supervisor, ops, base + 20, "gen-1")
    assert supervisor.state.distribution_seen is None
    _boundary(supervisor, ops, base + 10 + sv.DISTRIBUTION_LIMIT_SECONDS, "gen-1")
    assert not ops.stopped


@pytest.mark.parametrize("cause", ["failed", "handoff", "ceiling", "usage_limit"])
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
    if cause == "usage_limit":
        ops.quota[orchestrator] = quota_failure.Failure(
            kind=quota_failure.USAGE_LIMIT, engine="claude", resets_at=None, waits=False
        )
    ops.status[orchestrator] = "failed" if cause in ("failed", "usage_limit") else "completed"
    supervisor.step(NOW + 20, "gen-2")
    assert supervisor.state.generation == 2 and not ops.stopped
    assert supervisor.state.distribution == "gen-2" and supervisor.state.distribution_seen is None
    _boundary(supervisor, ops, NOW + 20 + sv.DISTRIBUTION_MIN_AGE_SECONDS + sv.DISTRIBUTION_LIMIT_SECONDS, "gen-2")
    assert supervisor.state.generation == 2, "続けて配布物の更新の交代は起きない"


def test_stop_request_keeps_the_distribution_record_across_restarts(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 10, "gen-2") == "stop"
    assert not ops.stopped and ops.started == ["orchestrator:0"], "停止要求では後任を起動しない"

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    assert again.state.distribution_first_at == NOW + 10
    _boundary(again, ops, NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS - 1, "gen-2")
    assert not ops.stopped
    _boundary(again, ops, NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS, "gen-2")
    assert again.state.generation == 2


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
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped
    stopped = json.loads((tmp_path / "supervisor" / "stopped.json").read_text(encoding="utf-8"))
    paused_at = NOW + 10 + sv.FAILURE_LIMIT - 1
    assert stopped["resume_at"] == paused_at + sv.FAILURE_PAUSE_SECONDS
    assert not ops.notified, "休止の後は自動で試し直すため、休止そのものは通知しない"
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
    assert successor is not None and restarted.state.generation == 2 and not ops.stopped


def test_user_message_and_quiet_period_wake_the_orchestrator(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 60, "gen-1")
    assert not ops.sent, "契機が無ければ起こさない"

    put(notes, "lane-02を止めて")
    supervisor.step(NOW + 70, "gen-1")
    assert "lane-02を止めて" in ops.sent[-1][1]
    supervisor.step(NOW + 75, "gen-1")
    assert len([text for _, text in ops.sent if "lane-02を止めて" in text]) == 1, "印の判定が済んだ伝言は送り直さない"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 70 + _EFFICIENCY_SECONDS + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert "定期" in ops.sent[-1][1]


def _periodic_keys(text: str) -> list[str]:
    return re.findall(r"(?:periodic-done|judgment) (\S+)で記録する", text)


def test_recorded_periodic_job_waits_until_its_next_due_time(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """オーケストレーターの仕事は期日の後の伝言へ毎回含め、記録したら次の期日まで入れない。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    directory = tmp_path / "supervisor"

    def wake(session: str, at: float) -> str:
        ops.end(session)
        ops.status[orchestrator] = "completed"
        supervisor.step(at, "gen-1")
        return ops.sent[-1][1]

    due = NOW + _EFFICIENCY_SECONDS
    assert _periodic_keys(wake("worker-a", due - 1)) == []
    text = wake("worker-b", due)
    assert _periodic_keys(text) == ["efficiency"] and "前回 記録なし" in text
    assert _periodic_keys(wake("worker-c", due + 60)) == ["efficiency"], "記録が無ければ次の起こしでも渡す"

    periodic.record(directory, orchestrator, ["efficiency"], at=due + 60)
    assert _periodic_keys(wake("worker-d", due + 120)) == []
    text = wake("worker-e", due + 60 + _EFFICIENCY_SECONDS)
    assert _periodic_keys(text) == ["efficiency"]
    assert f"前回 {supervisor_lines.clock(due + 60)}" in text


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
