import json
from pathlib import Path

from agent_toolkit._common import context_policy
from agent_toolkit._hooks.context_boundary import boundary_notice

_SESSION = "dcb8d198-f0ed-4558-a1a6-1e6533542bc6"


def _append(path: Path, *entries: dict) -> None:
    with path.open("a", encoding="utf-8") as stream:
        for entry in entries:
            stream.write(json.dumps(entry) + "\n")


def _usage(tokens: int) -> dict:
    return {"type": "assistant", "sessionId": _SESSION, "message": {"usage": {"input_tokens": tokens}}}


def test_notifies_once_then_allows_notification_after_compaction(tmp_path: Path) -> None:
    trace = tmp_path / f"{_SESSION}.jsonl"
    payload = {"transcript_path": str(trace)}
    boundary = context_policy.BOUNDARY_TOKENS
    _append(trace, _usage(boundary))
    assert boundary_notice(_SESSION, payload) is None
    _append(trace, _usage(boundary + 1))
    assert boundary_notice(_SESSION, payload | {"runtime": "agy"}) is None
    assert boundary_notice(_SESSION, payload)
    assert boundary_notice(_SESSION, payload) is None
    _append(trace, {"type": "system", "subtype": "compact_boundary", "sessionId": _SESSION})
    assert boundary_notice(_SESSION, payload) is None
    _append(trace, _usage(boundary + 2))
    assert boundary_notice(_SESSION, payload)
    assert boundary_notice(_SESSION, payload) is None
