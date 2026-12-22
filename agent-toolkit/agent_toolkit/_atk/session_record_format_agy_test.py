import json

from agent_toolkit._atk import session_record_format


def test_native_records_project_events() -> None:
    entries = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": "<USER_REQUEST>\n日本語で直して\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("pytest -q")}}],
        },
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": "Command exited with code 0."},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "修正を完了した"},
    ]
    assert [event.kind for event in session_record_format.agy_events(entries)] == [
        "user",
        "tool_call",
        "tool_result",
        "assistant",
    ]


def test_stream_tool_updates_keep_one_call() -> None:
    entries = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": 4,
                "step_type": "tool",
                "state": state,
                "tool_name": "read_file",
                "tool_info": {"parameters": {"Path": json.dumps("/work/file")}, "result": "本文"},
            },
        }
        for state in ("ACTIVE", "DONE")
    ]
    events = session_record_format.agy_events(entries)
    assert [event.kind for event in events] == ["tool_call", "tool_result"]
    assert events[0].call_id == events[1].call_id
