import datetime
import json
from pathlib import Path

import pytest
import session_review_evidence as evidence
from agent_toolkit._testing.session_evidence_support import events_by_kind, read_jsonl, write_jsonl
from cost_metrics import _root_sessions, _scan_sessions


def test_native_user_answers_tools_and_stats(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "brain/conversation/.system_generated/logs/transcript_full.jsonl"
    write_jsonl(
        path,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\n調査して\n</USER_REQUEST>",
                "created_at": "2026-10-22T00:00:00Z",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "input_tokens": 30,
                "cache_read_tokens": 5,
                "output_tokens": 10,
                "created_at": "2026-10-22T00:00:01Z",
                "tool_calls": [
                    {
                        "name": "ask_question",
                        "args": {"questions": json.dumps([{"question": "反映範囲は？", "options": ["全体", "一部"]}])},
                    }
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "content": "Created At: 時刻\nCompleted At: 時刻\nA1: 全体",
                "created_at": "2026-10-22T00:00:04Z",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "了解した",
                "created_at": "2026-10-22T00:00:05Z",
            },
        ],
    )
    assert evidence.main([str(path), "--user-events"]) == 0
    users = events_by_kind(read_jsonl(capsys, raw=True), "user")
    assert [event["text"] for event in users] == ["調査して", "全体"]
    assert all(event["record"] == "agy:conversation" for event in users)
    assert users[1]["assistant_context"][0]["question"] == "反映範囲は？"
    assert users[1]["user_response"] == [{"answers": ["全体"]}]
    assert evidence.main([str(path), "--tool-calls"]) == 0
    calls = events_by_kind(read_jsonl(capsys, raw=True), "tool-call")
    assert len(calls) == 1 and calls[0]["tool"] == "ask_question"
    assert evidence.main([str(path), "--stats"]) == 0
    stats = read_jsonl(capsys, raw=True)
    summary = events_by_kind(stats, "stats-summary")[0]
    assert summary["engine"] == "agy"
    assert summary["tokens"]["input_tokens"] == 30
    assert summary["tokens"]["cache_read_input_tokens"] == 5
    assert events_by_kind(stats, "stats-tool")[0]["count"] == 1


def test_bundle_keeps_the_whole_question(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "brain/conversation/.system_generated/logs/transcript_full.jsonl"
    question = "長い問い" * 600

    def call(step: int, name: str, args: dict) -> dict:
        created = f"2026-10-22T00:00:0{step}Z"
        calls = [{"name": name, "args": args}]
        return {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": created, "tool_calls": calls}

    write_jsonl(
        path,
        [
            call(1, "ask_question", {"questions": json.dumps([{"question": question}])}),
            call(2, "run_command", {"CommandLine": json.dumps("echo " + "a" * 3000)}),
        ],
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    assert evidence.main([str(path), "--bundle", str(bundle)]) == 0
    capsys.readouterr()
    rows = [json.loads(line) for line in (bundle / "conversation.jsonl").read_text(encoding="utf-8").splitlines()]
    calls = {row["tool"]: row for row in rows if row["kind"] == "tool-call"}
    assert question in calls["ask_question"]["text"]
    assert calls["run_command"]["text_truncated"] is True


def test_native_delegates_cost_discovery_and_quote_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    brain = tmp_path / ".gemini/antigravity-cli/brain"
    child = brain / "child/.system_generated/logs/transcript_full.jsonl"
    write_jsonl(
        child,
        [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-10-22T00:00:01Z",
                "content": "子の報告",
                "input_tokens": 7,
                "output_tokens": 2,
            }
        ],
    )
    parent = brain / "parent/.system_generated/logs/transcript_full.jsonl"
    entries = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": "<USER_REQUEST>\n子へ調査を依頼して\n</USER_REQUEST>",
            "created_at": "2026-10-22T00:00:00Z",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "invoke_subagent", "args": {"Prompt": json.dumps("調査")}}],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "content": "Created the following subagent:\n"
            + json.dumps({"conversationId": "child", "logAbsoluteUri": child.as_uri()}, indent=2),
        },
    ]
    write_jsonl(parent, entries)
    write_jsonl(parent.with_name("transcript.jsonl"), entries)
    assert evidence.main([str(parent), "--stats"]) == 0
    stats = read_jsonl(capsys, raw=True)
    total = events_by_kind(stats, "stats-total")[0]
    assert total["agent_thread_counts"] == {"agy": 1}
    assert total["tokens"]["input_tokens"] == 7
    roots, _paths, _coverage = _scan_sessions({"agy": brain}, datetime.datetime(2026, 10, 21, tzinfo=datetime.UTC))
    assert [row.item.record_id for row in _root_sessions(roots)] == ["agy:parent"]

    assert evidence.main([str(parent), "--user-events"]) == 0
    extracted = capsys.readouterr().out
    users = [json.loads(line) for line in extracted.splitlines() if json.loads(line).get("kind") == "user"]
    assert len(users) == 1
    assert "子へ調査を依頼して" in users[0]["text"]


def test_delegated_stream_still_extracts_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "delegate.jsonl"
    write_jsonl(
        path,
        [
            {"event": "init", "init": {"conversation_id": "delegate"}},
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "step_index": 1,
                    "usage": {"input_tokens": 10, "output_tokens": 3, "cache_read_tokens": 2},
                },
            },
            {"event": "result", "result": {"status": "ERROR", "error": "失敗", "response": "失敗を報告する"}},
        ],
    )
    assert evidence.main([str(path)]) == 0
    events = read_jsonl(capsys, raw=True)
    assert any(event.get("kind") == "failed-tool" for event in events)
    assert evidence.main([str(path), "--stats"]) == 0
    summary = events_by_kind(read_jsonl(capsys, raw=True), "stats-summary")[0]
    assert summary["tokens"]["output_tokens"] == 3
