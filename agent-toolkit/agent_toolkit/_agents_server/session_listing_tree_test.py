from __future__ import annotations

import json
import os
import pathlib
import sqlite3

import pytest

from agent_toolkit._agents_server import session_listing
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import agents_db, process_identity, session_activity
from agent_toolkit._common import state_paths as _state_paths


@pytest.fixture(name="state_root")
def _state_root() -> pathlib.Path:
    return _state_paths.state_dir()


def _register_supervisor(state_root: pathlib.Path, supervisor_id: str) -> None:
    directory = orchestrator_identity.supervisor_directory(state_root)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "state.json").write_text(json.dumps({"supervisor_id": supervisor_id}), encoding="utf-8")


def _register_direct_root(state_root: pathlib.Path, session_id: str, *, engine: str = "codex") -> None:
    identity = process_identity.ProcessIdentity.of(os.getpid())
    assert identity is not None
    session_activity.record_activity(
        {"session_id": session_id, "hook_event_name": "SessionStart"},
        process=session_activity.HostProcess(engine, identity),
        state_root=state_root,
    )


def _insert_agent(
    connection: sqlite3.Connection,
    *,
    agent_id: str,
    owner_root: str,
    parent_id: str | None = None,
    conv_id: str,
    label: str,
    state: str = "active",
    status: str = "running",
    started_at: str = "2026-12-29T09:00:00+09:00",
    display_parent_id: str | None = None,
    result_waiting: bool = False,
    extra_convs: tuple[str, ...] = (),
) -> None:
    caller: dict[str, object] = {"environment": {}}
    if display_parent_id is not None:
        caller["display_parent_id"] = display_parent_id
    row = {
        "session_id": agent_id,
        "turn_seq": 1,
        "status": status,
        "label": label,
        "launch_kind": "delegate",
        "engine": "codex",
        "model": "gpt-5.4",
        "effort": "high",
        "connection": "subscription",
        "started_at": started_at,
        "updated_at": started_at,
    }
    opening = agents_db.create(
        connection,
        agent_id=agent_id,
        owner_root=owner_root,
        owner_writer="root.json",
        launcher=parent_id or owner_root,
        parent_id=parent_id,
        cwd="/work",
        caller=caller,
        plugin_root="/plugin",
        launch={},
        row=row,
    )
    agents_db.update(connection, agent_id, state="active", conv_id=conv_id)
    for old_conv in extra_convs:
        connection.execute("INSERT OR IGNORE INTO conversations(conv_id, agent_id) VALUES(?,?)", (old_conv, agent_id))
    if state == "done":
        result = {"status": status, "agent_message": "完了"} if result_waiting else None
        agents_db.finish_turn(
            connection,
            agent_id,
            turn_seq=1,
            row=row,
            result=result,
            answers={opening: {}},
        )


def test_cross_owner_children_nest_under_process_loop_and_keep_path_when_parent_settled(
    state_root: pathlib.Path,
) -> None:
    supervisor = "sup-f4a0f9a6"
    _register_supervisor(state_root, supervisor)
    parent_id = "a2-62ba69da-0000-4000-8000-000000000001"
    parent_conv = "01a2bf25-0000-4000-8000-000000000001"
    trials = [
        ("a2-28e24f39-0000-4000-8000-000000000001", "conv-trial-1", "2026-12-29T09:01:00+09:00"),
        ("a2-662152e7-0000-4000-8000-000000000002", "conv-trial-2", "2026-12-29T09:02:00+09:00"),
        ("a2-7dfc61c9-0000-4000-8000-000000000003", "conv-trial-3", "2026-12-29T09:03:00+09:00"),
    ]
    with agents_db.connect() as connection:
        _insert_agent(
            connection,
            agent_id=parent_id,
            owner_root=supervisor,
            conv_id=parent_conv,
            label="lane-01-exec",
            state="active",
            status="running",
            started_at="2026-12-29T09:00:00+09:00",
        )
        for trial_id, conv_id, started_at in trials:
            _insert_agent(
                connection,
                agent_id=trial_id,
                owner_root=parent_conv,
                parent_id=parent_id,
                conv_id=conv_id,
                label="delegate",
                state="done",
                status="completed",
                started_at=started_at,
                result_waiting=True,
            )

    [root] = session_listing.serve_agent_listing()
    assert root["id"] == supervisor and root["name"] == "process-loop"
    assert [(c["id"], c["depth"], c["name"], c.get("record_id")) for c in root["children"]] == [
        (parent_id, 1, "lane-01-exec (codex:gpt-5.4/high)", parent_conv),
        (trials[0][0], 2, "delegate (codex:gpt-5.4/high)", "conv-trial-1"),
        (trials[1][0], 2, "delegate (codex:gpt-5.4/high)", "conv-trial-2"),
        (trials[2][0], 2, "delegate (codex:gpt-5.4/high)", "conv-trial-3"),
    ]
    groups = session_listing.list_groups(human=True, root_session_id=None, include_terminated=False)
    cli_rows = session_listing.tree_rows(groups, restrict_roots=True)
    assert cli_rows[0] == f"root {supervisor}"
    assert [left for left, _ in cli_rows[1:] if isinstance(left, str)] == [
        f"└─ {parent_id}",
        f"   ├─ {trials[0][0]}",
        f"   ├─ {trials[1][0]}",
        f"   └─ {trials[2][0]}",
    ]

    with agents_db.connect() as connection:
        agents_db.finish_turn(
            connection,
            parent_id,
            turn_seq=1,
            row={
                "session_id": parent_id,
                "turn_seq": 1,
                "status": "completed",
                "label": "lane-01-exec",
                "launch_kind": "delegate",
                "engine": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "connection": "subscription",
                "started_at": "2026-12-29T09:00:00+09:00",
                "updated_at": "2026-12-29T09:05:00+09:00",
            },
            result=None,
        )

    [settled_root] = session_listing.serve_agent_listing()
    parent_row = settled_root["children"][0]
    assert parent_row["id"] == parent_id and parent_row["depth"] == 1
    assert parent_row.get("path_only") is True
    assert parent_row["status"] == "" and parent_row["running"] is False
    assert [c["id"] for c in settled_root["children"][1:]] == [t[0] for t in trials]
    assert all(c["depth"] == 2 and c["status"] == "completed" for c in settled_root["children"][1:])

    with agents_db.connect() as connection:
        for trial_id, _, _ in trials:
            pending = agents_db.pending_reports(connection, [trial_id])
            agents_db.consume(connection, [row["id"] for row in pending])
    assert session_listing.serve_agent_listing() == []


def test_handoff_direct_root_auto_review_and_unknown_root_rules(state_root: pathlib.Path) -> None:
    supervisor = "sup-loop"
    direct_root = "direct-user-conv"
    _register_supervisor(state_root, supervisor)
    _register_direct_root(state_root, direct_root, engine="claude")

    lane_agent = "a2-11111111-1111-4111-8111-111111111111"
    lane_child = "a2-22222222-2222-4222-8222-222222222222"
    auto_review = "a2-33333333-3333-4333-8333-333333333333"
    orphan_under_sup = "a2-44444444-4444-4444-8444-444444444444"
    unknown_auto = "a2-55555555-5555-4555-8555-555555555555"
    direct_child = "a2-66666666-6666-4666-8666-666666666666"

    with agents_db.connect() as connection:
        _insert_agent(
            connection,
            agent_id=lane_agent,
            owner_root=supervisor,
            conv_id="conv-new",
            extra_convs=("conv-old",),
            label="lane-01-exec",
            started_at="2026-12-29T09:00:00+09:00",
        )
        _insert_agent(
            connection,
            agent_id=lane_child,
            owner_root="conv-old",
            parent_id=None,
            conv_id="conv-child",
            label="delegate",
            started_at="2026-12-29T09:01:00+09:00",
        )
        _insert_agent(
            connection,
            agent_id=auto_review,
            owner_root="random-review-root-1",
            parent_id=None,
            conv_id="conv-review",
            label="allocation-review",
            display_parent_id=lane_agent,
            started_at="2026-12-29T09:02:00+09:00",
        )
        _insert_agent(
            connection,
            agent_id=orphan_under_sup,
            owner_root=supervisor,
            parent_id="a2-99999999-9999-4999-8999-999999999999",
            conv_id="conv-orphan",
            label="lane-02-exec",
            started_at="2026-12-29T09:03:00+09:00",
        )
        _insert_agent(
            connection,
            agent_id=unknown_auto,
            owner_root="random-review-root-old",
            parent_id=None,
            conv_id="conv-old-review",
            label="allocation-review",
            started_at="2026-12-29T09:04:00+09:00",
        )
        _insert_agent(
            connection,
            agent_id=direct_child,
            owner_root=direct_root,
            parent_id=None,
            conv_id="conv-direct-child",
            label="explore",
            started_at="2026-12-29T09:05:00+09:00",
        )

    assert auto_review not in agents_db.receivable(None, None, None, parent=lane_agent)

    roots = {root["id"]: root for root in session_listing.serve_agent_listing()}
    assert set(roots) == {supervisor, direct_root}
    assert [(c["id"], c["depth"]) for c in roots[supervisor]["children"]] == [
        (lane_agent, 1),
        (lane_child, 2),
        (auto_review, 2),
        (orphan_under_sup, 1),
    ]
    assert [(c["id"], c["depth"]) for c in roots[direct_root]["children"]] == [(direct_child, 1)]
    all_ids = [c["id"] for root in roots.values() for c in root["children"]]
    assert len(all_ids) == len(set(all_ids))
    assert unknown_auto not in all_ids


def test_direct_root_keeps_running_and_unsettled_children_after_session_end_and_sweep(
    state_root: pathlib.Path,
) -> None:
    direct_root = "direct-ended-conv"
    _register_direct_root(state_root, direct_root, engine="claude")
    running_child = "a2-77777777-7777-4777-8777-777777777771"
    unsettled_child = "a2-77777777-7777-4777-8777-777777777772"
    with agents_db.connect() as connection:
        _insert_agent(
            connection,
            agent_id=running_child,
            owner_root=direct_root,
            conv_id="conv-run",
            label="delegate",
            state="active",
            status="running",
            started_at="2026-12-29T09:00:00+09:00",
        )
        _insert_agent(
            connection,
            agent_id=unsettled_child,
            owner_root=direct_root,
            conv_id="conv-done",
            label="delegate",
            state="done",
            status="completed",
            started_at="2026-12-29T09:01:00+09:00",
            result_waiting=True,
        )

    def assert_both_visible() -> None:
        [root] = session_listing.serve_agent_listing()
        assert root["id"] == direct_root
        assert [c["id"] for c in root["children"]] == [running_child, unsettled_child]
        groups = session_listing.list_groups(human=True, root_session_id=None, include_terminated=False)
        cli_rows = session_listing.tree_rows(groups, restrict_roots=True)
        assert cli_rows[0] == f"root {direct_root}"
        assert [row["session_id"] for row in (item[1] for item in cli_rows[1:] if isinstance(item, tuple))] == [
            running_child,
            unsettled_child,
        ]

    assert_both_visible()
    session_activity.record_activity(
        {"session_id": direct_root, "hook_event_name": "SessionEnd"},
        state_root=state_root,
    )
    assert_both_visible()
    session_activity.sweep_exited_records(state_root=state_root)
    assert_both_visible()
    [after_end] = session_listing.serve_agent_listing()
    assert after_end["status"] == "終了"

    with agents_db.connect() as connection:
        agents_db.finish_turn(
            connection,
            running_child,
            turn_seq=1,
            row={"session_id": running_child, "turn_seq": 1, "status": "completed", "label": "delegate"},
            result=None,
        )
        pending = agents_db.pending_reports(connection, [unsettled_child])
        agents_db.consume(connection, [row["id"] for row in pending])
    assert session_listing.serve_agent_listing() == []
