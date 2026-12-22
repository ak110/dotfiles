"""定期のキューの点検が、着手する担当のいない`high`のWIを渡すことの試験。  pyfltr: allow-comment"""

from __future__ import annotations

import types
from typing import Any

import pytest

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import (
    periodic_commands,
    report_history,
    snapshot,
)
from agent_toolkit._atk.loop.periodic_commands_test import (  # noqa: F401
    SINCE,
    _atk,
    _context,
    _entry,
    _iso,
    _Queue,
    _queue,
    _worktree,
)
from agent_toolkit._atk.wi import listing_candidates
from agent_toolkit._common import session_registry
from agent_toolkit._testing.wi_entry_files import with_observation


def _owner(kind: str, session: str = "worker", host: str | None = None) -> dict[str, str]:
    here = place.current()
    return {
        "id": "a" * 32,
        "host": host or here.host,
        **({"user": here.user} if here.user else {}),
        **({"system": here.system} if here.system else {}),
        "kind": kind,
        "session": session,
        "acquired": _iso(SINCE),
    }


@pytest.mark.parametrize(
    ("division", "metadata", "lane", "reported"),
    [
        (listing_candidates.UNASSIGNED, {}, None, True),
        (listing_candidates.IN_LANE, {"state": "inbox"}, True, True),
        (listing_candidates.RESUME, {"state": "processing", "owner": _owner("process_loop")}, None, True),
        (listing_candidates.ELSEWHERE, {"state": "processing", "owner": _owner("delegate", "active")}, None, False),
        (listing_candidates.ELSEWHERE, {"state": "processing", "owner": _owner("delegate", "ended")}, None, True),
        (listing_candidates.ELSEWHERE, {"state": "processing", "owner": _owner("delegate", host="other")}, None, False),
        (listing_candidates.ELSEWHERE, {"state": "processing", "owner": _owner("conversation")}, None, False),
        (listing_candidates.IN_LANE, {"state": "processing", "owner": _owner("process_loop")}, True, False),
        (listing_candidates.IN_LANE, {"state": "processing", "owner": _owner("process_loop")}, False, True),
        (listing_candidates.IN_LANE, {"state": "processing", "owner": _owner("process_loop")}, None, False),
    ],
    ids=[
        "unassigned",
        "lane-not-started",
        "no-worker",
        "worker-active",
        "worker-ended",
        "other-place",
        "conversation",
        "lane-running",
        "lane-stopped",
        "lane-processed",
    ],
)
def test_queue_reports_high_until_a_worker_runs(
    context: periodic_commands.Context,
    queue: _Queue,
    monkeypatch: pytest.MonkeyPatch,
    division: str,
    metadata: dict[str, Any],
    lane: bool | None,
    reported: bool,
) -> None:
    """担当が動いていない間は再判定のたびに急ぎで知らせ、動いている項目と別の場所の項目は知らせない。  pyfltr: allow-comment"""
    from agent_toolkit._atk.loop import lane_presence

    rows = [] if lane is None else [{"lane": "lane-01", "worker_running": lane, "remaining_wis": ["high.md"]}]
    monkeypatch.setattr(lane_presence, "resources", lambda: (rows, False))
    phases = {"active": session_registry.Phase.RUNNING, "ended": session_registry.Phase.MISSING}
    monkeypatch.setattr(
        lane_presence.session_registry, "resolve_conversation", lambda session: types.SimpleNamespace(phase=phases[session])
    )
    queue.entries = [_entry("high.md", **metadata)]
    queue.queue["high"] = {"high.md": division}
    for _ in range(2):
        result = queue.run(context)
        assert ("priority: highのWIが1件ある: high.md" in result.text) is reported
        assert result.urgent is reported


@pytest.mark.parametrize("running,ready", [(True, True), (False, True), (False, False)])
def test_presence_after_sync(context, queue, monkeypatch, tmp_path, capsys, running, ready):
    import argparse

    from agent_toolkit._atk.loop import cli, lane_presence

    rows = [{"lane": "lane-03", "worker_running": running, "remaining_wis": ["ready.md", "observe.md"]}]
    monkeypatch.setattr(lane_presence, "resources", lambda: (rows, False))
    queue.entries = [
        _entry("ready.md"),
        _entry("observe.md", text=with_observation("# 観測\n")),
    ]

    def scan(*args, actionable, **kwargs):
        synced = ["status", "--pull", "--json"] in queue.atk.calls
        if synced == ready:
            actionable.add("ready.md")
        actionable.add("observe.md")
        return queue.queue

    monkeypatch.setattr(snapshot, "scan_queue", scan)
    result = queue.run(context)
    monkeypatch.setattr(cli.runner, "root", lambda: tmp_path)
    monkeypatch.setattr(cli, "print_throughput", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.orchestrator_status, "session_state", lambda *args: (None, None))
    monkeypatch.setattr(cli.snapshot, "merge_wait_line", lambda *args: "")
    cli.print_status(context.notes, local=True)
    out = capsys.readouterr().out
    (tmp_path / "state.json").write_text('{"orchestrator":"first"}')
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    monkeypatch.setattr(cli.snapshot, "collect", lambda: {"next_release": None})
    parser = argparse.ArgumentParser()
    cli.build_judgment_parser(parser)
    body = tmp_path / "report.md"
    body.write_text("## 進行中の変更\n画面", encoding="utf-8")
    args = parser.parse_args(["report", "--file", str(body), "--checked-at", "2026-01-01T01:02:03+09:00"])
    assert cli.cmd_judgment(args) == 0
    for text in [result.text, out, report_history.read(tmp_path)[0]["text"]]:
        assert ("担当停止" in text) == (ready and not running)
        assert "observe.md" not in text
