"""知らせの種類ごとに、すぐ起こすか、まとめる期限まで待つか。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物の操作で置き換える。リリースの便の締切は`supervisor_notices_test`が扱う。
"""

from __future__ import annotations

import pathlib
from collections.abc import Callable

import pytest

from agent_toolkit._atk.loop import periodic, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, ROUTINE, FakeOps, _ids, _started

WAIT = supervisor_records.DELIVERY_DEADLINE_SECONDS


def _with_notice(supervisor: sv.Supervisor, ops: FakeOps) -> None:
    ops.end("worker", text=ROUTINE)
    path = supervisor.directory / "notices.md"
    path.write_text("後から失敗したjob", encoding="utf-8")
    ops.entries[-1]["row"]["notice_path"] = str(path)


_URGENT: dict[str, Callable[[sv.Supervisor, FakeOps], None]] = {
    "message": lambda supervisor, _ops: supervisor.state.pending.append({"id": "m-1", "text": "lane-02を止めて"}),
    "release": lambda supervisor, _ops: supervisor.state.pending.append({"id": "m-2", "release": "m-1"}),
    "uwi-answer": lambda supervisor, _ops: supervisor.state.pending.append(
        {"id": "uwi-a", "uwi_answered": "a.md", "target_repo": "repo"}
    ),
    "notice": lambda _supervisor, ops: ops.notice("worker"),
    "end-with-notice": _with_notice,
    "failed-end": lambda _supervisor, ops: ops.end("worker", status="failed", text=ROUTINE),
    "interrupted-end": lambda _supervisor, ops: ops.end("worker", status="interrupted", text=ROUTINE),
    "blocked-end": lambda _supervisor, ops: ops.end("worker", text="確認した\n  続行できない区分: owner_input"),
    "report-without-notice": lambda _supervisor, ops: ops.end("lane", text="引き渡し完了\n報告: /nonexistent/ready.json"),
    "important-audit": lambda supervisor, _ops: supervisor.state.pending.append(
        {"id": "audit-1", "audit": "オーケストレーターへの伝言:\n- 【重要】枠が尽きる"}
    ),
}
_ROUTINE: dict[str, Callable[[sv.Supervisor, FakeOps], None]] = {
    "completed-end": lambda _supervisor, ops: ops.end("worker", text=ROUTINE),
    "audit": lambda supervisor, _ops: supervisor.state.pending.append(
        {"id": "audit-1", "audit": "オーケストレーターへの伝言:\n- 点検の順を直す"}
    ),
}


@pytest.mark.parametrize("kind", _URGENT)
def test_news_that_needs_a_decision_wakes_at_once_with_the_waiting_news(tmp_path: pathlib.Path, kind: str) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.end("routine-worker", text=ROUTINE)
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent
    _URGENT[kind](supervisor, ops)
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1
    ids = _ids(ops.sent[0][1])
    assert len(ids) == 2 and "end-1" in ids, "待っていた知らせも同じ伝言で渡す"
    assert not supervisor.state.pending


@pytest.mark.parametrize("kind", _ROUTINE)
def test_routine_news_waits_for_company_until_the_deadline(tmp_path: pathlib.Path, kind: str) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    _ROUTINE[kind](supervisor, ops)
    supervisor.step(NOW + 10, "gen-1")
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW + 10 + WAIT - 1, "gen-1")
    assert not ops.sent, "スーパーバイザーを再起動しても、到着から数えた期限まで待つ"
    supervisor.step(NOW + 10 + WAIT, "gen-1")
    assert len(ops.sent) == 1 and len(_ids(ops.sent[0][1])) == 1
    assert not supervisor.state.pending


def test_waiting_news_is_not_announced_as_a_probe_of_a_released_session(tmp_path: pathlib.Path) -> None:
    """解放された会話へは、急がない知らせを期限まで待たせ、「新しい契機は無い」と並べて送らない。  pyfltr: allow-comment"""
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = None
    ops.released.add(orchestrator)
    ops.end("worker", text=ROUTINE)
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent
    supervisor.step(NOW + 10 + WAIT, "gen-1")
    assert _ids(ops.sent[0][1]) == ["end-1"] and "新しい契機は無い" not in ops.sent[0][1]


def test_due_periodic_jobs_wait_for_company_until_the_deadline(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.state.last_wake_at = due = NOW + next(job.interval for job in periodic.JOBS if not job.command)
    supervisor.step(due + WAIT - 1, "gen-1")
    assert not ops.sent
    supervisor.step(due + WAIT, "gen-1")
    assert len(ops.sent) == 1 and list(supervisor.state.periodic_sent) == ["efficiency"]
