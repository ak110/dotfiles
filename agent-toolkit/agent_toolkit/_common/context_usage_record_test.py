import json
from pathlib import Path

import pytest

from agent_toolkit._common import context_policy, context_usage_record

_SESSION = "1b143aeb-6e14-4cf0-b93e-344932d8a4a8"
_CHILD = "01a24427-4a89-70d1-bd7d-d4ad2b8f70b9"
_OTHER = "01a2459a-da60-78d1-a000-3d33e8f4cd48"


def _sample(engine: str, tokens: int) -> dict:
    if engine == "claude":
        return {
            "type": "assistant",
            "sessionId": _SESSION,
            "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": tokens - 2, "output_tokens": 1}},
        }
    return {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {"total_tokens": 2_000_000},
                "last_token_usage": {"input_tokens": tokens - 1, "cached_input_tokens": tokens - 2, "output_tokens": 1},
            },
        },
    }


def _append(path: Path, *entries: dict) -> None:
    with path.open("a", encoding="utf-8") as stream:
        for entry in entries:
            stream.write(json.dumps(entry) + "\n")


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_uses_current_usage_not_cumulative_or_before_compaction(tmp_path: Path, engine: str) -> None:
    path = tmp_path / (f"{_SESSION}.jsonl" if engine == "claude" else f"rollout-1-{_SESSION}.jsonl")
    if engine == "codex":
        _append(path, _turn("test-turn"))
    boundary = context_policy.BOUNDARY_TOKENS
    for offset in (-1, 0, 1):
        _append(path, _sample(engine, boundary + offset))
        usage = context_usage_record.context_usage(_SESSION, engine, str(path))
        assert usage.tokens == boundary + offset
        assert context_policy.boundary_due(usage.tokens) == (offset > 0)
    marker = {"type": "system", "subtype": "compact_boundary"} if engine == "claude" else {"type": "compacted"}
    _append(path, marker)
    result = context_usage_record.context_usage(_SESSION, engine, str(path))
    assert result.tokens is None and result.compacted_at > 0
    _append(path, _sample(engine, 18_000), {"type": "user"})
    next_usage = context_usage_record.context_usage(_SESSION, engine, str(path))
    assert (next_usage.tokens, next_usage.compacted_at) == (18_000, result.compacted_at)


def test_requires_correct_transcript_and_does_not_use_other_claude_conversations(tmp_path: Path) -> None:
    sample = _sample("claude", 99_000)
    path = tmp_path / f"{_SESSION}.jsonl"
    _append(
        path, sample, {**_sample("claude", 400_000), "sessionId": "other"}, {**_sample("claude", 450_000), "isSidechain": True}
    )
    assert context_usage_record.context_usage(_SESSION, "claude", str(path)).tokens == 99_000
    assert context_usage_record.context_usage("other", "claude", str(path)).tokens is None
    assert context_usage_record.context_usage(_SESSION, "agy", str(path)).tokens is None
    assert context_usage_record.context_usage(_SESSION, "claude", path.name).tokens is None


def test_codex_response_usage_precedes_later_token_count(tmp_path: Path) -> None:
    path = tmp_path / f"rollout-1-{_SESSION}.jsonl"
    response = {
        "type": "token_usage_record",
        "payload": {
            "session_id": _SESSION,
            "usage": {"input_tokens": 390_000, "cached_input_tokens": 200_000, "output_tokens": 12},
            "thread_token_usage": {"total_tokens": 2_000_000},
        },
    }
    _append(
        path,
        _turn("test-turn"),
        _sample("codex", 18_000),
        response,
        {"type": "event_msg", "payload": {"type": "item_completed"}},
    )
    assert context_usage_record.context_usage(_SESSION, "codex", str(path)).tokens == 390_012
    _append(path, {"type": "compacted"})
    assert context_usage_record.context_usage(_SESSION, "codex", str(path)).tokens is None


def test_returns_unmeasured_when_latest_record_is_incomplete(tmp_path: Path) -> None:
    path = tmp_path / f"rollout-1-{_SESSION}.jsonl"
    _append(
        path,
        _turn("test-turn"),
        _sample("codex", 440_000),
        {"type": "event_msg", "payload": {"type": "token_count", "info": {}}},
    )
    assert context_usage_record.context_usage(_SESSION, "codex", str(path)).tokens is None


def test_codex_hook_requires_current_rollout_turn(tmp_path: Path) -> None:
    path = tmp_path / f"rollout-1-{_SESSION}.jsonl"
    _append(path, {"type": "turn_context", "payload": {"turn_id": "parent"}}, _sample("codex", 390_100))
    assert context_usage_record.context_usage(_SESSION, "codex", str(path), codex_turn_id="parent").tokens == 390_100
    assert context_usage_record.context_usage(_SESSION, "codex", str(path), codex_turn_id="child").tokens is None
    _append(path, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "new"}})
    assert context_usage_record.context_usage(_SESSION, "codex", str(path), codex_turn_id="parent").tokens is None


def _turn(turn_id: str) -> dict:
    return {"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn_id}}


@pytest.mark.parametrize("turn_id", [None, "next"])
def test_codex_wait_and_hook_do_not_use_a_previous_turns_usage(tmp_path: Path, turn_id: str | None) -> None:
    path = tmp_path / f"rollout-1-{_SESSION}.jsonl"
    _append(path, _turn("previous"), _sample("codex", 390_000), _turn("next"))
    assert context_usage_record.context_usage(_SESSION, "codex", str(path), codex_turn_id=turn_id).tokens is None
    _append(path, _sample("codex", 12_000))
    assert context_usage_record.context_usage(_SESSION, "codex", str(path), codex_turn_id=turn_id).tokens == 12_000
    _append(path, {"type": "compacted"})
    assert context_usage_record.context_usage(_SESSION, "codex", str(path), codex_turn_id=turn_id).tokens is None


def test_compaction_position_uses_physical_crlf_offsets(tmp_path: Path) -> None:
    path = tmp_path / f"{_SESSION}.jsonl"
    previous = json.dumps({"type": "user", "content": "読取り\u2028結果"}, ensure_ascii=False).encode()
    marker = json.dumps({"type": "system", "subtype": "compact_boundary", "sessionId": _SESSION}).encode()
    current = json.dumps(_sample("claude", 385_001)).encode()
    path.write_bytes(b"\r\n".join((previous, marker, current, b"")))
    usage = context_usage_record.context_usage(_SESSION, "claude", str(path))
    assert usage.tokens == 385_001
    assert usage.compacted_at == len(previous) + len(b"\r\n") + 1


def test_claude_child_reads_only_its_own_record(tmp_path: Path) -> None:
    parent = tmp_path / f"{_SESSION}.jsonl"
    _append(parent, _sample("claude", 420_000))
    children = tmp_path / _SESSION / "subagents"
    children.mkdir(parents=True)

    def child(agent_id: str, tokens: int) -> dict:
        return {**_sample("claude", tokens), "isSidechain": True, "agentId": agent_id}

    _append(children / "agent-a1.jsonl", child("a1", 99_000), {**_sample("claude", 430_000), "isSidechain": True})
    _append(children / "agent-a2.jsonl", child("a2", 440_000))
    assert context_usage_record.context_usage(_SESSION, "claude", str(parent), agent_id="a1").tokens == 99_000
    assert context_usage_record.context_usage(_SESSION, "claude", str(parent), agent_id="a2").tokens == 440_000
    assert context_usage_record.context_usage(_SESSION, "claude", str(parent)).tokens == 420_000
    assert context_usage_record.context_usage(_SESSION, "claude", str(parent), agent_id="a3").tokens is None
    assert context_usage_record.context_usage(_SESSION, "claude", str(parent), agent_id="../a1").tokens is None
    assert context_usage_record.context_usage(_SESSION, "claude", None, agent_id="a1").tokens is None
    _append(children / "agent-a1.jsonl", {"type": "system", "subtype": "compact_boundary", "sessionId": _SESSION})
    assert context_usage_record.context_usage(_SESSION, "claude", str(parent), agent_id="a1").tokens == 99_000
    _append(children / "agent-a1.jsonl", {**child("a1", 1), "type": "system", "subtype": "compact_boundary"})
    usage = context_usage_record.context_usage(_SESSION, "claude", str(parent), agent_id="a1")
    assert usage.tokens is None and usage.compacted_at > 0
    assert usage.record == str(children / "agent-a1.jsonl")


def test_codex_child_reads_its_thread_rollout_not_the_parents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    day = tmp_path / "sessions" / "2026" / "12" / "05"
    day.mkdir(parents=True)
    parent = day / f"rollout-1-{_SESSION}.jsonl"
    _append(parent, _turn("root"), _sample("codex", 420_000))

    def usage_record(thread_id: str, tokens: int) -> dict:
        usage = {"input_tokens": tokens - 1, "output_tokens": 1}
        return {"type": "token_usage_record", "payload": {"session_id": _SESSION, "thread_id": thread_id, "usage": usage}}

    _append(day / f"rollout-2-{_CHILD}.jsonl", _turn("child-turn"), usage_record(_CHILD, 390_000))
    _append(day / f"rollout-3-{_OTHER}.jsonl", _turn("other-turn"), usage_record(_CHILD, 12_000))
    child = day / f"rollout-2-{_CHILD}.jsonl"
    for transcript in (str(child), None):
        usage = context_usage_record.context_usage(_SESSION, "codex", transcript, agent_id=_CHILD)
        assert (usage.tokens, usage.record) == (390_000, str(child))
    assert context_usage_record.context_usage(_SESSION, "codex", str(parent), agent_id=_CHILD).tokens is None
    other_turn = context_usage_record.context_usage(_SESSION, "codex", str(child), codex_turn_id="root", agent_id=_CHILD)
    assert other_turn.tokens is None
    assert context_usage_record.context_usage(_SESSION, "codex", None, agent_id=_OTHER).tokens is None
    assert context_usage_record.context_usage(_SESSION, "codex", str(parent), codex_turn_id="root").tokens == 420_000
