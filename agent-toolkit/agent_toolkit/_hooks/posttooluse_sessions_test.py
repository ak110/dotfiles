import json
import pathlib

import pytest

from agent_toolkit._testing.posttooluse_support import (
    _run,
)


@pytest.mark.parametrize(
    ("extra", "env", "expected"),
    [
        ({}, {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, "context_handoff"),
        ({"agent_id": "a1"}, {}, "context_handoff"),
        ({}, {}, "セッションの容量と作業の区切り"),
    ],
)
def test_context_boundary_reaches_delegates_and_children(
    tmp_path: pathlib.Path, extra: dict[str, str], env: dict[str, str], expected: str
) -> None:
    sid = "0d7c1f5e-58a4-4d3c-9a43-5c1f0f6f8d21"
    transcript = tmp_path / f"{sid}.jsonl"
    usage = {"type": "assistant", "sessionId": sid, "message": {"usage": {"input_tokens": 400_000}}}
    transcript.write_text(json.dumps(usage) + "\n", encoding="utf-8")
    child = tmp_path / sid / "subagents" / "agent-a1.jsonl"
    child.parent.mkdir(parents=True)
    child.write_text(json.dumps({**usage, "isSidechain": True, "agentId": "a1"}) + "\n", encoding="utf-8")
    result = _run(
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": str(transcript)},
            "tool_response": {},
            "transcript_path": str(transcript),
            "cwd": str(tmp_path),
            **extra,
        },
        state_dir=tmp_path / "state",
        extra_env={"AGENT_TOOLKIT_DELEGATED_SESSION": "", "AGENT_TOOLKIT_OWNER_SESSION": "", **env},
    )
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert expected in context
    for instruction in ("compact_conversation", "resume: true"):
        assert (instruction in context) == (not extra and not env)
