"""待機記録が掃除で作り直された後も、スーパーバイザーが担当の終了を渡す振る舞い。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import time

from agent_toolkit._agents_server import shared_sweep, wait_journal
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started


def test_worker_ends_reach_the_orchestrator_after_the_journal_was_swept(tmp_path: pathlib.Path) -> None:
    """7日より長く止めた間に待機記録が消え、番号が1へ戻っても、終了と本文を取り違えずに届ける。  pyfltr: allow-comment"""
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    root, state_root = supervisor.supervisor_id, tmp_path / "state"

    def finish(name: str) -> None:
        body = tmp_path / f"{name}.md"
        body.write_text(f"続行できない区分: {name}の報告", encoding="utf-8")
        row = {"session_id": name, "status": "completed", "agent_message_path": str(body)}
        wait_journal.record(root, [([f"end:{name}:1:t"], row)], recipient=root, state_root=state_root)

    ops.journal = lambda: wait_journal.entries(wait_journal.journal_path(root, state_root))  # type: ignore[method-assign]
    for index in range(5):
        finish(f"old-{index}")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 60, "gen-1")
    assert supervisor.state.ingested == 5

    directory = state_root / "agents-server" / root
    week_ago = time.time() - 8 * 86400
    for path in [*directory.rglob("*"), directory]:
        os.utime(path, (week_ago, week_ago))
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=state_root)
    assert not directory.exists()

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    for index in range(3):
        finish(f"new-{index}")
    ops.status[orchestrator] = "completed"
    again.step(NOW + 8 * 86400, "gen-1")
    delivered = ops.sent[-1][1]
    assert all(f"new-{index}の報告" in delivered for index in range(3)) and "old-" not in delivered
