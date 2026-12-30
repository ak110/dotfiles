import json
from pathlib import Path

import pytest

from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import agents_db, context_policy
from agent_toolkit._hooks.context_boundary import boundary_notice
from agent_toolkit._testing import agent_rows

_SESSION = "dcb8d198-f0ed-4558-a1a6-1e6533542bc6"
_CHILD = "01a24427-4a89-70d1-bd7d-d4ad2b8f70b9"


def _append(path: Path, *entries: dict) -> None:
    with path.open("a", encoding="utf-8") as stream:
        for entry in entries:
            stream.write(json.dumps(entry) + "\n")


def _orchestrate(session: str) -> str:
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / state_file.NAME).write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrator": session}), encoding="utf-8"
    )
    return str(orchestrator_identity.orchestrator_cwd())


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


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_notifies_after_compaction_leaves_tail_without_rechecking_history(tmp_path: Path, engine: str) -> None:
    trace = tmp_path / (f"{_SESSION}.jsonl" if engine == "claude" else f"rollout-1-{_SESSION}.jsonl")
    payload = {"transcript_path": str(trace)}
    boundary = context_policy.boundary_tokens(engine)

    def sample(tokens: int) -> None:
        if engine == "claude":
            _append(trace, _usage(tokens))
        else:
            _append(
                trace,
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "next"}},
                {
                    "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": tokens}}},
                },
            )

    if engine == "codex":
        payload.update({"source": "codex", "turn_id": "next", "hook_event_name": "PostToolUse"})
    marker = (
        {"type": "system", "subtype": "compact_boundary", "sessionId": _SESSION}
        if engine == "claude"
        else {"type": "compacted"}
    )
    env: dict[str, str] = {}
    if engine == "codex":
        payload["cwd"] = _orchestrate(_SESSION)
        env["AGENT_TOOLKIT_OWNER_SESSION"] = "supervisor"
    sample(boundary + 1)
    assert boundary_notice(_SESSION, payload, env)
    _append(trace, marker, {"type": "user", "content": "x" * 270_000})
    for tokens in (boundary - 1, boundary):
        sample(tokens)
        assert boundary_notice(_SESSION, payload, env) is None
    sample(boundary + 1)
    assert boundary_notice(_SESSION, payload, env)
    _append(trace, {"type": "user", "content": "x" * 270_000})
    sample(boundary + 1)
    assert boundary_notice(_SESSION, payload, env) is None


def _trace(directory: Path, engine: str, session: str, tokens: int) -> tuple[Path, dict]:
    trace = directory / (f"{session}.jsonl" if engine == "claude" else f"rollout-1-{session}.jsonl")
    payload: dict = {"transcript_path": str(trace)}
    if engine == "claude":
        _append(trace, {**_usage(tokens), "sessionId": session})
        return trace, payload
    payload.update({"source": "codex", "turn_id": "next", "hook_event_name": "PostToolUse"})
    _append(
        trace,
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "next"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": tokens}}}},
    )
    return trace, payload


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_only_codex_orchestrator_is_notified_at_codex_boundary(tmp_path: Path, engine: str) -> None:
    tokens = context_policy.CODEX_BOUNDARY_TOKENS + 1
    _trace_path, payload = _trace(tmp_path, engine, _SESSION, tokens)
    notice = boundary_notice(_SESSION, payload, {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"})
    assert notice is None

    main = "7c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f"
    _trace_path, payload = _trace(tmp_path, engine, main, tokens)
    notice = boundary_notice(main, payload, {})
    assert notice is None

    other = "5b0c7d0e-3f4a-4b7c-9d2e-1a2b3c4d5e6f"
    _trace_path, payload = _trace(tmp_path, engine, other, tokens)
    payload["cwd"] = _orchestrate(other)
    orchestrator = boundary_notice(other, payload, {"AGENT_TOOLKIT_OWNER_SESSION": "supervisor"})
    assert (orchestrator is not None and "process-loop handoff" in orchestrator and "単価が2倍" in orchestrator) is (
        engine == "codex"
    )


@pytest.mark.parametrize(
    ("environ", "handoff"),
    [({}, False), ({"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, True), ({"AGENT_TOOLKIT_OWNER_SESSION": "owner"}, True)],
)
def test_delegated_session_is_told_to_hand_off_unfinished_work(tmp_path: Path, environ: dict[str, str], handoff: bool) -> None:
    trace = tmp_path / f"{_SESSION}.jsonl"
    _append(trace, _usage(context_policy.BOUNDARY_TOKENS + 1))
    notice = boundary_notice(_SESSION, {"transcript_path": str(trace)}, environ)
    assert notice is not None
    assert ("context_handoff" in notice) is handoff


@pytest.mark.parametrize("orchestrator", [True, False])
def test_orchestrator_is_told_only_to_request_rotation(tmp_path: Path, orchestrator: bool) -> None:
    trace = tmp_path / f"{_SESSION}.jsonl"
    cwd = _orchestrate(_SESSION) if orchestrator else tmp_path
    payload = {"transcript_path": str(trace), "cwd": str(cwd)}
    environ = {"AGENT_TOOLKIT_OWNER_SESSION": "supervisor"}
    boundary = context_policy.ORCHESTRATOR_BOUNDARY_TOKENS if orchestrator else context_policy.BOUNDARY_TOKENS
    _append(trace, _usage(boundary))
    assert boundary_notice(_SESSION, payload, environ) is None
    _append(trace, _usage(boundary + 1))
    notice = boundary_notice(_SESSION, payload, environ)
    assert notice is not None
    assert ("process-loop handoff" in notice) is orchestrator
    assert ("context_handoff" in notice) is not orchestrator


def test_agent_sharing_the_orchestrator_directory_is_told_to_hand_off_as_an_agent(tmp_path: Path) -> None:
    payload = {"cwd": _orchestrate("orchestrator")}
    agent_rows.start("a2-worker", "supervisor")
    environ = {"AGENT_TOOLKIT_OWNER_SESSION": "supervisor", agents_db.AGENT_ENV: "a2-worker"}
    codex = "7c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f"
    _record, codex_payload = _trace(tmp_path, "codex", codex, context_policy.CODEX_BOUNDARY_TOKENS + 1)
    assert boundary_notice(codex, payload | codex_payload, environ) is None

    trace = tmp_path / f"{_SESSION}.jsonl"
    payload["transcript_path"] = str(trace)
    _append(trace, _usage(context_policy.BOUNDARY_TOKENS))
    assert boundary_notice(_SESSION, payload, environ) is None
    for tokens in (context_policy.BOUNDARY_TOKENS + 1, context_policy.ROTATION_CEILING_TOKENS + 1):
        _append(trace, _usage(tokens))
        notice = boundary_notice(_SESSION, payload, environ)
        assert notice is not None and "context_handoff" in notice and "process-loop handoff" not in notice


def test_successor_not_yet_recorded_is_told_to_request_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trace = tmp_path / f"{_SESSION}.jsonl"
    payload = {"cwd": _orchestrate("predecessor"), "transcript_path": str(trace)}
    monkeypatch.setattr(orchestrator_identity, "supervisor_of_agent", {"a2-next": "supervisor"}.get)
    environ = {"AGENT_TOOLKIT_OWNER_SESSION": "supervisor", agents_db.AGENT_ENV: "a2-next"}
    _append(trace, _usage(context_policy.ORCHESTRATOR_BOUNDARY_TOKENS + 1))
    notice = boundary_notice(_SESSION, payload, environ)
    assert notice is not None and "process-loop handoff" in notice


@pytest.mark.parametrize("environ", [{}, {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}])
def test_claude_child_is_told_once_to_hand_off_from_its_own_usage(tmp_path: Path, environ: dict[str, str]) -> None:
    parent = tmp_path / f"{_SESSION}.jsonl"
    _append(parent, _usage(context_policy.BOUNDARY_TOKENS + 50_000))
    record = tmp_path / _SESSION / "subagents" / "agent-a1.jsonl"
    record.parent.mkdir(parents=True)
    payload = {"transcript_path": str(parent), "agent_id": "a1"}

    def child(tokens: int) -> dict:
        return {**_usage(tokens), "isSidechain": True, "agentId": "a1"}

    _append(record, child(context_policy.BOUNDARY_TOKENS))
    assert boundary_notice(_SESSION, payload, environ) is None
    _append(record, child(context_policy.BOUNDARY_TOKENS + 1))
    notice = boundary_notice(_SESSION, payload, environ)
    assert notice is not None and "context_handoff" in notice and "process-loop" not in notice
    assert f"{context_policy.HANDOFF_MIN_RESPONSES}応答を超えて" in notice
    assert boundary_notice(_SESSION, payload, environ) is None
    _append(record, {**child(1), "type": "system", "subtype": "compact_boundary"}, child(context_policy.BOUNDARY_TOKENS + 2))
    assert boundary_notice(_SESSION, payload, environ)
    assert boundary_notice(_SESSION, {"transcript_path": str(parent)}, environ)


@pytest.mark.parametrize("child", [False, True], ids=["delegated", "agent-child"])
def test_delegate_is_told_once_more_at_ceiling_to_hand_off_regardless_of_remaining_work(tmp_path: Path, child: bool) -> None:
    trace = tmp_path / f"{_SESSION}.jsonl"
    payload = {"transcript_path": str(trace)}
    environ = {} if child else {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}
    record, extra = trace, {}
    if child:
        record = tmp_path / _SESSION / "subagents" / "agent-a1.jsonl"
        record.parent.mkdir(parents=True)
        payload["agent_id"] = "a1"
        extra = {"isSidechain": True, "agentId": "a1"}

    def notice(tokens: int) -> str | None:
        _append(record, {**_usage(tokens), **extra})
        return boundary_notice(_SESSION, payload, environ)

    first, ceiling = context_policy.BOUNDARY_TOKENS + 1, context_policy.ROTATION_CEILING_TOKENS
    compact = {"type": "system", "subtype": "compact_boundary", "sessionId": _SESSION, **extra}
    conditional = f"{context_policy.HANDOFF_MIN_RESPONSES}応答を超えて"
    for _ in range(2):
        text = notice(first)
        assert text is not None and conditional in text
        assert notice(ceiling) is None
        text = notice(ceiling + 1)
        assert text is not None and conditional not in text
        assert "見込みによらず" in text and "context_handoff" in text
        assert notice(ceiling + 2) is None
        assert notice(first) is None
        assert notice(ceiling + 3) is None
        _append(record, compact)
    text = notice(ceiling + 1)
    assert text is not None and conditional not in text
    assert notice(first) is None
    assert notice(ceiling + 2) is None


@pytest.mark.parametrize("orchestrator", [True, False], ids=["orchestrator", "interactive"])
def test_ceiling_does_not_repeat_notice_for_sessions_that_do_not_hand_off(tmp_path: Path, orchestrator: bool) -> None:
    trace = tmp_path / f"{_SESSION}.jsonl"
    payload = {"transcript_path": str(trace)}
    environ = {}
    if orchestrator:
        payload["cwd"] = _orchestrate(_SESSION)
        environ = {"AGENT_TOOLKIT_OWNER_SESSION": "supervisor"}
    _append(trace, _usage(context_policy.BOUNDARY_TOKENS + 1))
    assert boundary_notice(_SESSION, payload, environ)
    _append(trace, _usage(context_policy.ROTATION_CEILING_TOKENS + 1))
    assert boundary_notice(_SESSION, payload, environ) is None


def test_codex_child_is_not_told_to_hand_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    day = tmp_path / "sessions" / "2026" / "12" / "05"
    day.mkdir(parents=True)
    usage = {"input_tokens": context_policy.CODEX_BOUNDARY_TOKENS + 1}
    record = day / f"rollout-1-{_CHILD}.jsonl"
    _append(
        record,
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "child-turn"}},
        {"type": "token_usage_record", "payload": {"session_id": _SESSION, "thread_id": _CHILD, "usage": usage}},
    )
    payload = {"source": "codex", "hook_event_name": "PostToolUse", "agent_id": _CHILD, "transcript_path": str(record)}
    assert boundary_notice(_SESSION, payload | {"turn_id": "root-turn"}) is None
    assert boundary_notice(_SESSION, payload | {"turn_id": "child-turn"}) is None
