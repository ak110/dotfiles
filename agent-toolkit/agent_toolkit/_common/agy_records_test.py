import json
from pathlib import Path

import pytest

from agent_toolkit._common import (
    agy_records,
    message_format,
    record_metadata_scan,
    runtime_identity,
    session_cost,
    session_record_data,
    session_record_paths,
    transcript,
)


@pytest.mark.parametrize("text_field", ["text", "text_delta"])
def test_stream_agent_response_preserves_text_and_original(text_field: str) -> None:
    entry = {
        "event": "step_update",
        "step_update": {
            "conversation_id": "agy-1",
            "step_index": 1,
            "step_type": "agent_response",
            "state": "DONE",
            text_field: "調査中",
        },
    }
    normalized = agy_records.normalize_entries([entry])[0]
    assert normalized["_agy_original"] is entry
    assert normalized["message"]["content"] == [{"type": "text", "text": "調査中"}]


def test_acp_and_legacy_events_render_in_the_same_log() -> None:
    old = {"event": "result", "result": {"response": "旧会話の返却"}}
    ask = {"type": "agent_toolkit_input", "engine": "agy", "prompt": "継続の依頼"}
    update = {
        "jsonrpc": "2.0",
        "method": "session/update",
        "timestamp": "2026-12-02T00:00:00Z",
        "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ACPの返却"}}},
    }
    entries = agy_records.normalize_entries([old, ask, update])
    assert [entry["_agy_original"] for entry in entries] == [old, ask, update]
    assert [(entry["type"], entry["message"]["content"][0]["text"]) for entry in entries] == [
        ("assistant", "旧会話の返却"),
        ("user", "継続の依頼"),
        ("assistant", "ACPの返却"),
    ]


def test_lines_without_speech_keep_their_place(tmp_path: Path) -> None:
    plan = {"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "plan", "entries": []}}}
    said = {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "返却"}}},
    }
    assert agy_records.normalize_entries([plan, said])[0] is plan
    path = tmp_path / "log.jsonl"
    path.write_text(f"{json.dumps(plan)}\n{json.dumps(said)}\n", encoding="utf-8")
    records = session_record_data._load_records_checked(str(path)).records
    assert records is not None
    assert [record.line for record in records] == [1, 2]
    assert records[1].entry["message"]["content"][0]["text"] == "返却"


def test_native_records_preserve_original_and_hook_view(tmp_path: Path) -> None:
    entries = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-10-22T01:00:00Z",
            "content": "<USER_REQUEST>\n日本語で直して\n</USER_REQUEST>\n<ADDITIONAL_METADATA>日時</ADDITIONAL_METADATA>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-22T01:00:01Z",
            "input_tokens": 12,
            "cache_read_tokens": 7,
            "output_tokens": 3,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("pytest -q")}}],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "created_at": "2026-10-22T01:00:04Z",
            "content": "Command exited with code 0.",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-22T01:00:05Z",
            "content": "修正を完了した",
            "input_tokens": 2,
            "output_tokens": 4,
        },
    ]
    path = tmp_path / "transcript_full.jsonl"
    raw = "\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries)
    path.write_text(raw, encoding="utf-8")
    normalized = agy_records.normalize_entries(entries)
    assert len(normalized) == len(entries)
    assert normalized[0]["_agy_original"] is entries[0]
    assert normalized[0]["message"]["content"][0]["text"] == "日本語で直して"
    assert normalized[1]["message"]["content"][0]["input"]["CommandLine"] == "pytest -q"
    assert normalized[2]["message"]["content"][0]["tool_use_id"] == "agy-1-0"
    canonical = agy_records.normalize_entries(entries, hook_view=True)
    call = canonical[1]["message"]["content"][0]
    assert call["name"] == "Bash" and call["input"]["command"] == "pytest -q"
    assert transcript.read_transcript_bytes(str(path)) == raw.encode()
    assert canonical[3]["message"]["content"][0]["text"] == "修正を完了した"


def test_only_a_send_injected_by_the_hook_counts_as_an_instruction() -> None:
    marker = message_format.request_marker(12)
    entries = [
        {"step_index": index, "source": source, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"}
        for index, (source, text) in enumerate(
            [
                ("USER_EXPLICIT", "依頼"),
                ("SYSTEM_SDK", message_format.auto_message(f"追送\n{marker}", source="agents-server", kind="delivery")),
                ("SYSTEM_SDK", "裏の処理が終わった"),
            ]
        )
    ]
    assert [entry.get("isMeta", False) for entry in agy_records.normalize_entries(entries)] == [False, False, True]


def test_result_is_not_given_to_a_call_interrupted_before_it(tmp_path: Path) -> None:
    def calls(step: int, *commands: str) -> dict[str, object]:
        tool_calls = [{"name": "run_command", "args": {"CommandLine": command}} for command in commands]
        return {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": tool_calls}

    def result(step: int, content: str) -> dict[str, object]:
        return {"step_index": step, "source": "MODEL", "type": "GENERIC", "content": content}

    entries = [
        calls(1, "interrupted"),
        {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "次の依頼"},
        calls(3, "first", "second"),
        result(4, "firstの結果"),
        result(5, "secondの結果"),
        calls(6, "third"),
        result(7, "thirdの結果"),
    ]
    path = tmp_path / "transcript_full.jsonl"
    path.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
    metadata = [record.entry for record in record_metadata_scan._metadata_records(path, [])]
    for normalized in (agy_records.normalize_entries(entries), metadata):
        results = [
            (block["tool_use_id"], block["content"])
            for entry in normalized
            for block in entry["message"]["content"]
            if block["type"] == "tool_result"
        ]
        assert results == [("agy-3-0", "firstの結果"), ("agy-3-1", "secondの結果"), ("agy-6-0", "thirdの結果")]


def test_native_discovery_prefers_complete_record(tmp_path: Path) -> None:
    logs = tmp_path / "antigravity-cli/brain/conversation/.system_generated/logs"
    logs.mkdir(parents=True)
    shortened = logs / "transcript.jsonl"
    complete = logs / "transcript_full.jsonl"
    shortened.write_text("", encoding="utf-8")
    complete.write_text("", encoding="utf-8")
    assert session_record_paths.agy_session_records(tmp_path) == (complete,)
    assert session_record_paths.agy_session_id(complete) == "conversation"
    complete.unlink()
    assert session_record_paths.agy_session_records(tmp_path) == (shortened,)


def test_usage_and_identity_only_use_explicit_observations() -> None:
    native = {
        "step_index": 1,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "model": "gemini-4-argon",
        "input_tokens": 100,
        "cache_read_tokens": 20,
        "output_tokens": 10,
    }
    assert runtime_identity.observed_identity(native, "agy") is None
    identity = runtime_identity.observed_identity({**native, "effort": "medium"}, "agy")
    assert identity and identity.machine == "agy:gemini-4-argon/medium"
    cost = session_cost.estimate_record(session_cost.CostRecord("agy:test", "agy", [native])).to_json()
    assert cost["unknown_responses"] == 1
    assert cost["unknown_tokens"]["cache_read_input_tokens"] == 20
    assert cost["estimated_usd"] is None


def test_hook_tool_arguments_decode_once() -> None:
    entry = {
        "step_index": 1,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "tool_calls": [{"name": "write_file", "args": {"Path": json.dumps("/work/result"), "Content": json.dumps("1")}}],
    }
    call = agy_records.normalize_entries([entry], hook_view=True)[0]["message"]["content"][0]
    assert call["name"] == "Write"
    assert call["input"] == {"file_path": "/work/result", "content": "1"}
