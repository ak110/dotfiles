"""交代の途中も伝言を処置する主体を絶やさず、前任が処置しなかった伝言を後任が特定できる振る舞い。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物の操作で置き換える。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ids, _started
from agent_toolkit._atk.loop.supervisor_usage_wait_test import _waiting

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def _request_handoff(tmp_path: pathlib.Path, orchestrator: str) -> None:
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": orchestrator, "note": "引き継ぎ"}), encoding="utf-8"
    )


def test_items_after_a_handoff_request_go_to_the_successor_with_the_last_turn_ids(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert [(session, _ids(text)) for session, text in ops.sent] == [(orchestrator, ["end-1"])]

    ops.status[orchestrator] = "running"
    _request_handoff(tmp_path, orchestrator)
    ops.end("worker-b")
    supervisor.step(NOW + sv.DELIVERY_DEADLINE_SECONDS + 100, "gen-1")
    assert len(ops.sent) == 1, "交代を求めた後は、turnの途中の前任へ届けない"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + sv.DELIVERY_DEADLINE_SECONDS + 130, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator]
    ops.status[successor] = "completed"
    supervisor.step(NOW + sv.DELIVERY_DEADLINE_SECONDS + 160, "gen-1")
    session, text = ops.sent[-1]
    assert session == successor and "end-2" in _ids(text), "求めた後に溜まった伝言は後任の最初の起こしに載る"
    assert "前任の最後のturnへ届けた伝言: [end-1]" in text, "前任の最後のturnへ届けたIDを後任へ渡す"


def test_a_failing_successor_launch_returns_delivery_to_the_requesting_predecessor(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    _request_handoff(tmp_path, orchestrator)
    ops.launch_results["orchestrator:1"] = "failed"
    supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.orchestrator == orchestrator and supervisor.state.pending_handoff is None
    assert supervisor.state.handoff_suspended is not None and not ops.stopped

    ops.end("worker-a")
    supervisor.step(NOW + 40, "gen-1")
    session, text = ops.sent[-1]
    assert session == orchestrator and "end-1" in _ids(text), "起動が成立しない間は前任が処置する"
    assert "交代の保留" in text

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 40 + supervisor_records.HANDOFF_RETRY_SECONDS, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator], "区切りで交代を試し直す"
    assert supervisor.state.handoff_suspended is None
    ops.end("worker-b")
    ops.status[successor] = "completed"
    supervisor.step(NOW + 100 + supervisor_records.HANDOFF_RETRY_SECONDS, "gen-1")
    assert ops.sent[-1][0] == successor and "end-2" in _ids(ops.sent[-1][1]), "後任の起動後は後任だけに届く"


def test_a_usage_limit_handoff_is_cancelled_when_the_predecessor_resumes(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    now = NOW + 10
    ops.quota[orchestrator] = _waiting(now + 3600)
    ops.launch_results["orchestrator:1"] = "unknown"
    supervisor.step(now, "gen-1")
    assert supervisor.state.pending_handoff is not None

    del ops.quota[orchestrator]
    ops.end("worker-a")
    supervisor.step(now + 30, "gen-1")
    assert supervisor.state.pending_handoff is None and supervisor.state.orchestrator == orchestrator
    assert "orchestrator:1" in supervisor.state.abandoned and not ops.stopped
    ops.status[orchestrator] = "completed"
    supervisor.step(now + 60, "gen-1")
    assert ops.sent[-1][0] == orchestrator and "end-1" in _ids(ops.sent[-1][1]), "溜まった伝言は前任へ届く"
    assert "orchestrator:2" not in ops.launches and supervisor.state.orchestrator == orchestrator, "後任は起動しない"


def test_a_context_ceiling_handoff_does_not_return_to_the_predecessor(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.tokens[orchestrator] = 10**9
    ops.launch_results["orchestrator:1"] = "failed"
    supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.handoff_suspended is None and supervisor.state.pending_handoff is not None
