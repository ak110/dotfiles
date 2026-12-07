"""保持期限で解放したオーケストレーターを、止まったと誤判定せずに同じ会話で起こす振る舞い。  pyfltr: allow-comment

agents_serverは、turnを終えて保持期限（30分）を過ぎた会話を解放する。
登録簿に再開の情報が残る会話は照会が終了の状態で示し、残らない会話は照会では不明と示されるが、どちらも送信で再開する。
"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ops, _started  # noqa: F401  # pylint: disable=unused-import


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


@pytest.mark.parametrize("failure", ["unresumable", "reply_failed"])
@pytest.mark.parametrize("shown", ["completed", None], ids=["registry", "server-only"])
def test_a_released_orchestrator_that_cannot_resume_is_replaced_with_the_pending_items(
    tmp_path: pathlib.Path, ops: FakeOps, shown: str | None, failure: str
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = shown
    ops.released.add(orchestrator)
    if failure == "unresumable":
        ops.unresumable.add(orchestrator)
    else:
        ops.replies = ["reply_failed"]
    ops.end("worker-a")
    supervisor.step(NOW + 1830, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator]
    assert len(supervisor.state.failures) == 1
    expected = {
        "unresumable": "オーケストレーターが止まった（送信で再開できない）",
        "reply_failed": "オーケストレーターへ伝言を届けられない（reply_failed）",
    }[failure]
    assert supervisor.state.orchestrators[-1]["reason"] == expected

    ops.status[successor] = "completed"
    supervisor.step(NOW + 1840, "gen-1")
    assert ops.sent[-1][0] == successor and "worker-a" in ops.sent[-1][1]


@pytest.mark.parametrize("shown", ["completed", None], ids=["registry", "server-only"])
def test_a_failing_send_replaces_the_orchestrator_only_after_failing_for_the_limit(
    tmp_path: pathlib.Path, ops: FakeOps, shown: str | None
) -> None:
    """送信の失敗は一時的なものを含むので、続いた時間が上限に届くまで交代しない。  pyfltr: allow-comment

    上限の前に届けば失敗の起点を消し、次の失敗はそこから数え直す。
    """
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = shown
    ops.released.add(orchestrator)
    ops.end("worker-a")
    start = NOW + 1830
    ops.replies = [sv.SEND_FAILED] * 3
    for at in (start, start + 30, start + sv.SEND_FAILURE_LIMIT_SECONDS - 1):
        supervisor.step(at, "gen-1")
        assert supervisor.state.orchestrator == orchestrator and not ops.stopped and supervisor.state.failures == []
    later = start + sv.SEND_FAILURE_LIMIT_SECONDS
    supervisor.step(later, "gen-1")
    assert [session for session, _ in ops.sent] == [orchestrator] and "worker-a" in ops.sent[0][1]
    assert supervisor.state.send_failed_since is None, "届いたら失敗の起点を消す"

    ops.status[orchestrator] = shown
    ops.end("worker-b")
    ops.replies = [sv.SEND_FAILED] * 2
    supervisor.step(later + 10, "gen-1")
    supervisor.step(later + 10 + sv.SEND_FAILURE_LIMIT_SECONDS, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator]
    assert len(supervisor.state.failures) == 1
    assert supervisor.state.orchestrators[-1]["reason"] == (
        f"オーケストレーターへの送信が{sv.SEND_FAILURE_LIMIT_SECONDS // 60}分失敗し続けた（再開できない）"
    )
    ops.status[successor] = "completed"
    supervisor.step(later + 20 + sv.SEND_FAILURE_LIMIT_SECONDS, "gen-1")
    assert ops.sent[-1][0] == successor and "worker-b" in ops.sent[-1][1]


def test_a_running_orchestrator_clears_the_failing_send(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    ops.replies = [sv.SEND_FAILED]
    supervisor.step(NOW + 60, "gen-1")
    assert supervisor.state.send_failed_since == NOW + 60
    ops.status[orchestrator] = "running"
    supervisor.step(NOW + 90, "gen-1")
    assert supervisor.state.send_failed_since is None
