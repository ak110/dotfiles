from __future__ import annotations

import itertools

import pytest

from agent_toolkit._common import process_loop_migration, process_loop_session


@pytest.mark.parametrize("operation", ["show", "kill", "send_message", "start", "collect_handoff"])
def test_only_the_bound_conversation_can_route_its_lanes(operation, tmp_path):
    migration = process_loop_migration.Migration(
        "coordinator", "claim", str(tmp_path / "legacy"), str(tmp_path / "current"), ("owned-lane",)
    )
    for same_thread, owned_lane, same_claim, initialized in itertools.product((False, True), repeat=4):
        environment = {
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1" if initialized else "0",
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "coordinator",
            process_loop_session.CLAIM_ENV: "claim" if same_claim else "other",
        }
        actual = migration.routes(
            operation,
            "owned-lane" if owned_lane else "other-lane",
            "coordinator" if same_thread else "other-thread",
            environment,
        )
        assert actual == (
            operation in {"show", "kill", "send_message"} and same_thread and owned_lane and same_claim and initialized
        )
