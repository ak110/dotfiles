"""保持期限で解放したオーケストレーターを、止まったと誤判定せずに同じ会話で起こす振る舞い。  pyfltr: allow-comment

agents_serverは、turnを終えて保持期限（30分）を過ぎた会話を解放する。
登録簿に再開の情報が残る会話は照会が終了の状態で示し、残らない会話は照会では不明と示されるが、どちらも送信で再開する。
"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ids, _ops, _started  # noqa: F401


@pytest.mark.parametrize("shown", ["completed", None], ids=["registry", "server-only"])
def test_an_orchestrator_released_while_waiting_is_woken_in_the_same_conversation(
    tmp_path: pathlib.Path, ops: FakeOps, shown: str | None
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 60, "gen-1")
    assert not ops.sent

    ops.status[orchestrator] = shown
    ops.released.add(orchestrator)
    supervisor.step(NOW + 1830, "gen-1")
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped
    assert supervisor.state.failures == [], "失敗に数えない"
    if shown is None:
        assert [session for session, _ in ops.sent] == [orchestrator], "照会で不明なら契機が無くても送って確かめる"

    ops.status[orchestrator] = shown
    ops.end("worker-a")
    supervisor.step(NOW + 3700, "gen-1")
    assert supervisor.state.orchestrator == orchestrator
    assert ops.sent[-1][0] == orchestrator and "worker-a" in ops.sent[-1][1]


@pytest.mark.parametrize("shown", ["completed", None], ids=["registry", "server-only"])
def test_a_released_orchestrator_that_cannot_resume_is_replaced_with_the_pending_items(
    tmp_path: pathlib.Path, ops: FakeOps, shown: str | None
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = shown
    ops.released.add(orchestrator)
    ops.unresumable.add(orchestrator)
    ops.end("worker-a")
    supervisor.step(NOW + 1830, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator]
    assert len(supervisor.state.failures) == 1
    assert supervisor.state.orchestrators[-1]["reason"] == "伝言を続けて渡せない"

    ops.status[successor] = "completed"
    supervisor.step(NOW + 1840, "gen-1")
    assert ops.sent[-1][0] == successor and "worker-a" in ops.sent[-1][1]


@pytest.mark.parametrize("reply", ["refused", "reserved"])
def test_a_message_not_taken_replaces_the_orchestrator_only_after_the_limit(
    tmp_path: pathlib.Path, ops: FakeOps, reply: str
) -> None:
    """足せないか受け取られない伝言は一時的なものを含むので、続いた時間が上限に届くまで交代しない。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    ops.replies = [reply] * 5
    start = NOW + 60
    supervisor.step(start, "gen-1")
    limit = start + 30 + supervisor_records.WAKE_TIMEOUT_SECONDS
    for at in (start + 30, limit - 1):
        supervisor.step(at, "gen-1")
        assert supervisor.state.orchestrator == orchestrator and not ops.stopped and not supervisor.state.failures
    ops.replies = []
    supervisor.step(limit, "gen-1")
    if reply == "refused":
        # 足せるようになれば、同じ会話へ1回だけ渡る。  # pyfltr: allow-comment
        assert [session for session, _ in ops.sent] == [orchestrator] and not ops.stopped
        return
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator]
    assert supervisor.state.orchestrators[-1]["reason"] == "伝言を期限までに受け取らない"
    ops.status[successor] = "completed"
    supervisor.step(limit + 30, "gen-1")
    assert [session for session, _ in ops.sent] == [successor] and "worker-a" in ops.sent[0][1]


def test_a_running_orchestrator_is_given_time_to_take_the_message(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """会話が動いている間は、伝言が渡らない時間を数えない。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    ops.replies = ["reserved"]
    supervisor.step(NOW + 60, "gen-1")
    supervisor.step(NOW + 90, "gen-1")
    ops.status[orchestrator] = "running"
    supervisor.step(NOW + 90 + supervisor_records.WAKE_TIMEOUT_SECONDS, "gen-1")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 120 + supervisor_records.WAKE_TIMEOUT_SECONDS, "gen-1")
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped and len(ops.wakes) == 1


@pytest.mark.parametrize("last", ["accepted", "not_delivered"])
def test_only_consecutive_refusals_replace_the_orchestrator(tmp_path: pathlib.Path, ops: FakeOps, last: str) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.replies = ["not_delivered", last]
    for offset in (60, 90):
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + offset, "gen-1")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 120, "gen-1")
    assert (supervisor.state.orchestrator == orchestrator) == (last == "accepted")
    assert [_ids(text) for _, _, text in ops.wakes[:2]] == [["end-1"], ["end-1"]]
