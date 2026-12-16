from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._common import session_launchers
from agent_toolkit._hooks import agents_server_observations


def test_start_observation_reuses_token_until_start_succeeds(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    session_id = "11111111-1111-4111-8111-111111111111"
    cwd = str(tmp_path / "work")
    base_input = {"cwd": cwd, "mode": "delegate", "model_type": "execute", "prompt": "同じ依頼"}

    first = agents_server_observations.start_observation_input(session_id, base_input, "main")
    assert first is not None
    token_first = first[session_launchers.START_OBSERVATION_KEY]

    retried = agents_server_observations.start_observation_input(session_id, base_input, "main")
    assert retried is not None
    assert retried[session_launchers.START_OBSERVATION_KEY] == token_first

    different_prompt = agents_server_observations.start_observation_input(
        session_id, {**base_input, "prompt": "別の依頼"}, "main"
    )
    assert different_prompt is not None
    assert different_prompt[session_launchers.START_OBSERVATION_KEY] != token_first

    different_actor = agents_server_observations.start_observation_input(session_id, base_input, "subagent-1")
    assert different_actor is not None
    assert different_actor[session_launchers.START_OBSERVATION_KEY] != token_first

    agents_server_observations.observe_tool(
        {
            "hook_event_name": "PostToolUse",
            "session_id": session_id,
            "tool_name": "mcp__plugin_agent-toolkit_agents_server__start",
            "tool_input": retried,
            "tool_response": {
                "structuredContent": {
                    "session_id": "22222222-2222-4222-8222-222222222222",
                    "status": "running",
                    "root_session_id": session_id,
                }
            },
        },
        session_id,
        "mcp__plugin_agent-toolkit_agents_server__start",
        retried,
        moved_to_background=False,
    )

    after_success = agents_server_observations.start_observation_input(session_id, base_input, "main")
    assert after_success is not None
    assert after_success[session_launchers.START_OBSERVATION_KEY] != token_first
