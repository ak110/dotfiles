from __future__ import annotations

import json
import pathlib

import pytest
import session_review_evidence as evidence
from agent_toolkit._common import display_time
from agent_toolkit._testing.helpers import _write_transcript
from agent_toolkit._testing.session_evidence_support import (
    read_jsonl,
    timestamped_entry,
    write_subagent,
)


def test_detail_returns_full_sent_body_without_other_tool_content(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "本文の中間も保存する。\n" * 1200
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "send",
                            "name": "mcp__agent-toolkit__send_to_user",
                            "input": {"message": body},
                        },
                        {"type": "tool_use", "id": "other", "name": "OtherTool", "input": {"message": "別ツールの入力"}},
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "send", "content": "表示した"},
                    ],
                },
            },
        ],
    )
    assert evidence.main([str(transcript), "--detail", "1", "--detail", "2"]) == 0
    events = read_jsonl(capsys)
    visible = [event for event in events if event.get("role") in {"assistant", "user"}]
    assert [event["text"] for event in visible] == [body]
    assert not visible[0].get("omitted")
    assert any(event.get("name") == "OtherTool" for event in events)


def test_observation_boundary_keeps_original_line_numbers(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            timestamped_entry("2026-09-01T00:00:03Z", "除外する先頭行"),
            timestamped_entry("2026-09-01T00:00:01Z", "保持する元の2行目"),
        ],
    )

    assert evidence.main([str(transcript), "--observation-boundary", "2026-09-01T00:00:02Z", "--detail", "2"]) == 0

    assert read_jsonl(capsys) == [
        {
            "kind": "detail",
            "line": 2,
            "timestamp": display_time.local_iso("2026-09-01T00:00:01Z"),
            "role": "user",
            "text": "保持する元の2行目",
        }
    ]


def test_detail_only_shows_codex_management_event_type_and_location(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "可視の本文"}],
                    "internal_chat_message_metadata_passthrough": "管理情報",
                },
            },
            {"type": "response_item", "payload": {"type": "reasoning", "encrypted_content": "非表示の値"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total": 5}}},
            {"type": "event_msg", "payload": {"type": "future_event", "raw": {"extra": "不可視"}}},
        ],
    )
    assert evidence.main([str(transcript), "--detail", "1", "--detail", "2", "--detail", "3", "--detail", "4"]) == 0
    events = read_jsonl(capsys)
    assert events[0]["text"] == "可視の本文"
    assert events[0]["role"] == "developer"
    assert [event["event_type"] for event in events[1:]] == ["reasoning", "token_count", "future_event"]
    assert [event["line"] for event in events] == [1, 2, 3, 4]
    assert all("text" not in event for event in events[1:])


def test_query_modes_ignore_structural_values_of_codex_envelopes(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "CommandExecution",
                        "id": "exec-1",
                        "command": ["echo", "ok"],
                        "status": "completed",
                        "stdout": "done",
                    },
                },
            }
        ],
    )

    assert evidence.main([str(transcript), "--grep", "completed"]) == 0
    assert read_jsonl(capsys) == [{"kind": "summary", "count": 0}]

    assert evidence.main([str(transcript), "--grep", "done"]) == 0
    assert read_jsonl(capsys) == [
        {"kind": "match", "line": 1, "timestamp": None, "text": "done"},
        {"kind": "summary", "count": 1},
    ]


def test_grep_mode_searches_nested_values_under_management_named_keys(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "uuid": "needle-value-uuid",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "c1", "name": "SomeTool", "input": {"mode": "needle-value"}}],
                },
            }
        ],
    )

    assert evidence.main([str(transcript), "--grep", "needle-value"]) == 0

    events = read_jsonl(capsys)
    assert events == [
        {"kind": "match", "line": 1, "timestamp": None, "text": "needle-value"},
        {"kind": "summary", "count": 1},
    ]


def test_detail_mode_keeps_tool_use_input_shapes_and_result_body(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Bash", "id": "c1", "input": {"command": "atk wi list", "n": 1}},
                        {"type": "tool_use", "name": "Read", "id": "c2", "input": {"file_path": "/tmp/x.md"}},
                        {"type": "tool_use", "name": "Agent", "id": "c3", "input": {"prompt": "依頼本文"}},
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "結果本文"}],
                },
            },
        ],
    )

    assert evidence.main([str(transcript), "--detail", "1", "--detail", "2"]) == 0

    events = read_jsonl(capsys)
    assert [event["line"] for event in events] == [1, 1, 1, 2]
    assert [event.get("name") for event in events[:3]] == ["Bash", "Read", "Agent"]
    assert events[0]["input"] == {"command": "atk wi list", "n": 1}
    assert events[1]["input"] == {"file_path": "/tmp/x.md"}
    assert events[2]["input"] == {"prompt": "依頼本文"}
    assert events[3] == {"kind": "detail", "line": 2, "timestamp": None, "tool": "c1", "text": "結果本文"}


@pytest.mark.parametrize(
    "content",
    [
        "<persisted-output>",
        "<persisted-output>\nOutput too large (76.4KB). Full output saved to: /tmp/tool-results/x.txt",
        "",
    ],
)
def test_detail_mode_returns_persisted_body_from_tool_use_result(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    content: str,
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "echo warning: real output"}}
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "c1", "content": content}],
                },
                "toolUseResult": {"stdout": "warning: real output", "stderr": ""},
            },
        ],
    )

    assert evidence.main([str(transcript), "--detail", "2"]) == 0

    assert read_jsonl(capsys) == [
        {"kind": "detail", "line": 2, "timestamp": None, "tool": "c1", "text": "warning: real output"}
    ]


def test_detail_mode_shares_one_clip_budget_across_entry_blocks(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Agent", "id": "c1", "input": {"prompt": "あ" * 9000}},
                        {"type": "tool_use", "name": "Agent", "id": "c2", "input": {"prompt": "い" * 9000}},
                        {"type": "tool_result", "tool_use_id": "c3", "content": "う" * 9000},
                        {"type": "tool_result", "tool_use_id": "c4", "content": ""},
                    ],
                },
            }
        ],
    )

    assert evidence.main([str(transcript), "--detail", "1"]) == 0

    events = read_jsonl(capsys)
    total = sum(len(event["input"]["prompt"]) for event in events if "input" in event)
    total += sum(len(event["text"]) for event in events if "text" in event)
    assert total <= 8000
    assert events[0]["input"]["prompt"].endswith("…[省略]")
    assert events[1]["input"]["prompt"] == ""
    assert events[2]["text"] == ""
    assert events[3]["text"] == ""
    assert all(event["omitted"] is True for event in events)


def test_detail_mode_marks_omission_when_budget_ends_exactly_before_next_value(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Agent", "id": "c1", "input": {"prompt": "あ" * 8000}},
                        {"type": "tool_use", "name": "Read", "id": "c2", "input": {"file_path": "/tmp/x.md"}},
                        {"type": "tool_result", "tool_use_id": "c3", "content": "後続本文"},
                    ],
                },
            }
        ],
    )

    assert evidence.main([str(transcript), "--detail", "1"]) == 0

    events = read_jsonl(capsys)
    assert len(events[0]["input"]["prompt"]) == 8000
    assert events[1]["input"]["file_path"] == ""
    assert events[2]["text"] == ""
    assert all(event["omitted"] is True for event in events)


def test_detail_mode_keeps_total_within_limit_for_many_string_values(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "id": "c1",
                            "input": {f"key{index}": "あ" * 20 for index in range(5000)},
                        }
                    ],
                },
            }
        ],
    )

    assert evidence.main([str(transcript), "--detail", "1"]) == 0

    events = read_jsonl(capsys)
    assert sum(len(value) for value in events[0]["input"].values()) <= 8000
    assert events[0]["omitted"] is True


def test_detail_mode_formats_entry_without_tool_blocks(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "依頼"}]},
            }
        ],
    )

    assert evidence.main([str(transcript), "--detail", "1"]) == 0

    events = read_jsonl(capsys)
    assert [event["kind"] for event in events] == ["detail"]
    assert "依頼" in events[0]["text"]


def test_detail_mode_rejects_line_number_outside_transcript(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(tmp_path, [{"type": "user", "message": {"role": "user", "content": "依頼"}}])

    assert evidence.main([str(transcript), "--detail", "9"]) == 2

    assert read_jsonl(capsys) == [{"kind": "error", "text": "行番号9は範囲外"}]


def test_detail_mode_rejects_space_separated_values(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [{"type": "user", "message": {"role": "user", "content": "依頼"}}],
    )

    with pytest.raises(SystemExit) as raised:
        evidence.main([str(transcript), "--detail", "1", "2"])

    assert raised.value.code == 2
    assert capsys.readouterr().out == ""


def test_grep_mode_reports_matching_lines_and_entry_count(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "依頼"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Bash", "id": "c1", "input": {"command": "atk wi list"}},
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "失敗: atk wi list"}],
                },
            },
        ],
    )

    assert evidence.main([str(transcript), "--grep", "atk wi"]) == 0

    events = read_jsonl(capsys)
    assert [event["kind"] for event in events] == ["match", "match", "summary"]
    assert [event["line"] for event in events[:2]] == [2, 3]
    assert events[-1]["count"] == 2


def test_grep_since_counts_only_matches_in_period_across_delegates(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    start = "2026-12-26T18:11:00Z"
    end = "2026-12-26T19:01:00Z"
    transcript = _write_transcript(
        tmp_path,
        [timestamped_entry(start, "一致"), timestamped_entry("2026-12-27T03:12:00+09:00", "一致")],
    )
    write_subagent(
        transcript.with_suffix("") / "subagents",
        "agent-child",
        [
            timestamped_entry(None, "一致"),
            timestamped_entry(start, "一致"),
            timestamped_entry(end, "一致"),
            timestamped_entry("2026-12-26T19:01:01Z", "一致"),
        ],
    )
    args = [str(transcript), "--grep", "一致", "--since", start]
    assert evidence.main([*args, "--observation-boundary", end]) == 0
    events = read_jsonl(capsys, raw=True)
    assert [(event["record"], event["line"]) for event in events if event["kind"] == "match"] == [
        ("claude:transcript", 2),
        ("claude:transcript/agent-child", 3),
    ]
    assert [event["count"] for event in events if event["kind"] == "summary"] == [1, 1, 2]

    assert evidence.main(args) == 0
    assert [event["count"] for event in read_jsonl(capsys, raw=True) if event["kind"] == "summary"] == [1, 2, 3]


def test_grep_mode_rejects_invalid_regular_expression(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(tmp_path, [{"type": "user", "message": {"role": "user", "content": "依頼"}}])

    assert evidence.main([str(transcript), "--grep", "["]) == 2

    events = read_jsonl(capsys)
    assert [event["kind"] for event in events] == ["error"]
    assert "正規表現が不正" in events[0]["text"]


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_fixed_string_mode_reports_each_query_without_bodies(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    runtime: str,
) -> None:
    text = "値 [.*] と同じ値 [.*]"
    entry = (
        {"type": "user", "timestamp": "2026-10-06T00:00:00Z", "message": {"role": "user", "content": text}}
        if runtime == "claude"
        else {
            "type": "response_item",
            "timestamp": "2026-10-06T00:00:00Z",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
        }
    )
    transcript = _write_transcript(tmp_path, [entry])

    assert evidence.main([str(transcript), "--fixed-string", "[.*]", "--fixed-string", "不在"]) == 0

    events = read_jsonl(capsys)
    assert events == [
        {
            "kind": "fixed-string-summary",
            "query": "[.*]",
            "count": 1,
            "locators": [
                {"record": f"{runtime}:transcript", "line": 1, "timestamp": display_time.local_iso("2026-10-06T00:00:00Z")}
            ],
        },
        {"kind": "fixed-string-summary", "query": "不在", "count": 0, "locators": []},
    ]
    assert text not in json.dumps(events, ensure_ascii=False)


def test_multi_line_detail_query_keeps_each_problem_locator_stable(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Bash", "id": "call-1", "input": {"command": "true"}},
                        {"type": "tool_use", "name": "Read", "id": "call-2", "input": {"file_path": "/tmp/x"}},
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call-1", "content": "別イベント"}],
                },
            },
        ],
    )
    query = "--detail 1 --detail 2"
    query_args = query.split()
    locators = [{"event_index": index} for index in range(3)]

    assert evidence.main([str(transcript), *query_args]) == 0
    first = read_jsonl(capsys)
    assert evidence.main([str(transcript), *query_args]) == 0
    second = read_jsonl(capsys)

    assert first == second
    assert [second[locator["event_index"]] for locator in locators] == first
    assert [event["line"] for event in second] == [1, 1, 2]
    assert second[2] == {"kind": "detail", "line": 2, "timestamp": None, "tool": "call-1", "text": "別イベント"}
    assert query == "--detail 1 --detail 2"
    assert "別イベント" not in query
    assert all(set(locator) == {"event_index"} for locator in locators)

    assert evidence.main([str(transcript), "--detail", "2"]) == 0
    individual = read_jsonl(capsys)
    assert individual[0] == second[2]
    assert individual[0] != second[0]


def test_detail_and_grep_include_timestamp(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "timestamp": "2026-09-25T01:02:03Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "name": "Bash", "id": "c1", "input": {"command": "needle"}}],
                },
            },
            {
                "type": "user",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "needle結果"}]},
            },
        ],
    )

    assert evidence.main([str(transcript), "--detail", "1", "--detail", "2"]) == 0
    assert [event["timestamp"] for event in read_jsonl(capsys)] == [display_time.local_iso("2026-09-25T01:02:03Z"), None]

    assert evidence.main([str(transcript), "--grep", "needle"]) == 0
    matches = [event for event in read_jsonl(capsys) if event["kind"] == "match"]
    assert [(event["line"], event["timestamp"]) for event in matches] == [
        (1, display_time.local_iso("2026-09-25T01:02:03Z")),
        (2, None),
    ]


def test_line_range_reads_the_conversation_in_order(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    call = {"type": "tool_use", "name": "Bash", "id": "c1", "input": {"command": "ls"}}
    result = {"type": "tool_result", "tool_use_id": "c1", "content": "結果" * 1000}
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "範囲の前"}},
            {"type": "user", "message": {"role": "user", "content": "依頼" * 1000}},
            {"type": "file-history-snapshot", "snapshot": {}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "返答"}, call]}},
            {"type": "user", "message": {"role": "user", "content": [result]}},
            {"type": "user", "message": {"role": "user", "content": "範囲の後"}},
        ],
    )
    for locator in ("main:2-5", "2-5"):
        assert evidence.main([str(transcript), "--detail", locator]) == 0
        events = read_jsonl(capsys)
        assert [event["line"] for event in events] == [2, 4, 4, 5]
        assert events[1]["text"] == "返答" and events[2]["input"] == {"command": "ls"}
        assert all(event["omitted"] and len(event["text"]) < 1100 for event in (events[0], events[3]))
    assert evidence.main([str(transcript), "--detail", "2"]) == 0
    assert read_jsonl(capsys)[0]["text"] == "依頼" * 1000, "1行の照会は全文を返す"
    assert evidence.main([str(transcript), "--detail", "main:90-99"]) == 2


def test_line_range_includes_every_message_that_user_events_returns(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def queued(prompt: str, **extra: object) -> dict[str, object]:
        return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": prompt, **extra}}

    delivery = '<atk-auto source="agents-server" kind="delivery">\n追送の本文\n</atk-auto>'
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "依頼"}},
            queued("途中の訂正", origin={"kind": "human"}),
            queued(delivery),
            queued("完了の通知", commandMode="task-notification"),
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "返答"}]}},
        ],
    )
    assert evidence.main([str(transcript), "--user-events"]) == 0
    listed = {event["line"] for event in read_jsonl(capsys) if event["kind"] == "user"}
    assert evidence.main([str(transcript), "--detail", "1-5"]) == 0
    events = read_jsonl(capsys)
    assert [(event["line"], event["role"]) for event in events] == [(1, "user"), (2, "user"), (3, "user"), (5, "assistant")]
    assert events[1]["text"] == "途中の訂正" and "追送の本文" in events[2]["text"]
    assert {1, 2} <= listed <= {event["line"] for event in events}
