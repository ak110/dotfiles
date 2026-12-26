from __future__ import annotations

import json
import os
import pathlib

import pytest

from agent_toolkit._atk import run_skill_execution, session_record_format
from agent_toolkit._common import automated_prompt, message_format, skill_modes


def _legacy_loop_goal() -> str:
    return automated_prompt.wrap(
        skill_modes.entry_launch("process-loop", free_text=False),
        source=automated_prompt.SOURCE_PROCESS_LOOP,
        kind=automated_prompt.KIND_GOAL,
    )


def _write_record(path: pathlib.Path, records: list[object], modified_at: int = 10) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(value if isinstance(value, str) else json.dumps(value) for value in records)
    path.write_text(f"{content}\n", encoding="utf-8")
    os.utime(path, (modified_at, modified_at))


def _claude_user_text_record(text: str) -> dict[str, object]:
    return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def _claude_assistant_text_record(text: str) -> dict[str, object]:
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def _codex_message_record(*, role: str, item_type: str, text: str) -> dict[str, object]:
    return {
        "type": "response_item",
        "payload": {"type": "message", "role": role, "content": [{"type": item_type, "text": text}]},
    }


def test_display_distinguishes_plugin_origin_from_human() -> None:
    records = [
        {**_claude_user_text_record("/compact 指示"), "origin": {"kind": "plugin", "name": "別プラグイン"}},
        {**_claude_user_text_record("/compact 指示"), "origin": {"kind": "human"}},
        _claude_user_text_record("/compact 指示"),
    ]
    events, _totals = session_record_format.claude_events(records)
    assert [event.kind for event in events] == ["injected", "user", "user"]


def test_display_keeps_queued_human_caption_at_its_record_line() -> None:
    prompt = [
        {"type": "text", "text": "画面の"},
        {"type": "image", "source": {"data": "aW1hZ2U="}, "text": "画像の偽本文"},
        {"type": "text", "text": "説明をして"},
    ]
    records: list[dict[str, object]] = [{"type": "queue-operation", "operation": "enqueue", "content": prompt}]
    records.extend(
        {
            "type": "attachment",
            "_serve_line": line,
            "attachment": {"type": "queued_command", "prompt": prompt, "origin": {"kind": origin}},
        }
        for line, origin in ((2, "human"), (3, "peer"))
    )
    events, _totals = session_record_format.claude_events(records)
    assert [(event.kind, event.text, event.line, event.ordinal) for event in events] == [("user", "画面の説明をして", 2, 0)]


def test_display_shows_delivery_queued_during_a_turn_apart_from_human_input() -> None:
    delivery = message_format.auto_message("実行中に届いた追送", source="agents-server", kind="delivery")
    records: list[dict[str, object]] = [
        {
            "type": "attachment",
            "_serve_line": line,
            "attachment": {"type": "queued_command", "prompt": prompt, "commandMode": "prompt", **origin},
        }
        for line, prompt, origin in (
            (1, delivery, {}),
            (2, "ユーザーの途中発話", {"origin": {"kind": "human"}}),
            (3, "配信ではない本文", {}),
        )
    ]
    events, _totals = session_record_format.claude_events(records)
    assert [(event.kind, event.text, event.line) for event in events] == [
        ("injected", delivery, 1),
        ("user", "ユーザーの途中発話", 2),
    ]


def test_codex_display_distinguishes_startup_notice_from_other_developer_messages() -> None:
    notice = message_format.delegation_notice_text()
    assert notice
    resources = message_format.auto_message("リソース案内", source="agent-toolkit", kind="plugin-resources")
    request = message_format.auto_message("調査を担当する", source="agents-server", kind="delivery")
    records: list[dict[str, object]] = [
        {"type": "response_item", "payload": {"type": "additional_tools", "role": "developer", "tools": []}},
        {"type": "response_item", "payload": {"type": "runtime_metadata", "role": "developer"}},
        _codex_message_record(role="developer", item_type="input_text", text=notice),
        _codex_message_record(role="developer", item_type="input_text", text=" "),
        _codex_message_record(role="developer", item_type="input_text", text=f"通知を引用: {notice}"),
        _codex_message_record(role="user", item_type="input_text", text=f"{resources}\n\n{request}"),
        _codex_message_record(role="user", item_type="input_text", text=request),
    ]
    events, _totals = session_record_format.codex_events(records)
    assert [(item.kind, item.initial_work) for item in events] == [
        ("injected", False),
        ("developer", False),
        ("developer", False),
        ("injected", True),
        ("injected", False),
    ]
    assert events[0].text == notice
    unrelated, _totals = session_record_format.codex_events(records[2:3])
    assert unrelated[0].kind == "developer"


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("source", ["process-loop", "run-skill"])
def test_display_marks_initial_goal_but_not_a_later_delivery(engine: str, source: str) -> None:
    goal = (
        _legacy_loop_goal()
        if source == "process-loop"
        else automated_prompt.wrap(
            run_skill_execution.build_goal(skill_modes.PROCESS_WI, "single-lane"),
            source=automated_prompt.SOURCE_RUN_SKILL,
            kind=automated_prompt.KIND_GOAL,
        )
    )
    delivery = message_format.auto_message("追送した依頼", source="agents-server", kind="delivery")
    notice = message_format.auto_message("規範", source="rules_context", kind="notice")
    texts = (notice, goal, delivery, goal, f"目標の引用: {goal}")
    if engine == "claude":
        events, _totals = session_record_format.claude_events([_claude_user_text_record(text) for text in texts])
    else:
        events, _totals = session_record_format.codex_events(
            [_codex_message_record(role="user", item_type="input_text", text=text) for text in texts]
        )
    assert [item.initial_work for item in events] == [False, True, False, False, False]
    assert all(item.kind == "injected" for item in events[:4])


class TestParsedRecords:
    @pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
    @pytest.mark.parametrize("ending", ["\n", "\r\n"])
    @pytest.mark.parametrize("trailing", ["", "\n"])
    def test_parse_records_uses_lf_boundaries(self, separator: str, ending: str, trailing: str) -> None:
        records = [_claude_user_text_record(f"前{separator}後"), _claude_assistant_text_record("回答")]
        text = ending.join(["", *(json.dumps(record, ensure_ascii=False) for record in records), ""])
        assert session_record_format.parse_records(text + trailing) == (records, 0)
        assert session_record_format.parse_records(text + ending + "{broken") == (records, 1)


def test_opencode_output_includes_reasoning() -> None:
    tokens = {"total": 172, "input": 100, "output": 45, "reasoning": 20, "cache": {"read": 5, "write": 2}}
    (event,) = session_record_format.opencode_events([{"type": "step_finish", "part": {"tokens": tokens, "cost": 0}}])
    assert event.usage is not None
    assert event.usage["output_tokens"] == 65
    assert sum(value for key, value in event.usage.items() if key.endswith("_tokens")) == tokens["total"]
