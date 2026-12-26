import json
import pathlib
import typing

from agent_toolkit._atk import session_scan


def _write(path: pathlib.Path, records: typing.Iterable[typing.Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        stream.writelines(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    return path


def test_summary_skips_plugin_origin_and_keeps_human(tmp_path: pathlib.Path) -> None:
    records = [
        {"type": "user", "origin": {"kind": "plugin", "name": "別プラグイン"}, "message": {"content": "/status"}},
        {"type": "user", "origin": {"kind": "human"}, "message": {"content": "/status"}},
    ]
    plugin = _write(tmp_path / "plugin.jsonl", records[:1])
    human = _write(tmp_path / "human.jsonl", records)
    assert session_scan.first_user_message(plugin, "claude") is None
    assert session_scan.first_user_message(human, "claude") == "/status"


def test_scan_record_distinguishes_no_user_record_from_textless_user_message(tmp_path: pathlib.Path) -> None:
    operational = _write(tmp_path / "a.jsonl", [{"type": "mode", "cwd": "/w"}, {"type": "system", "subtype": "x"}])
    textless = _write(tmp_path / "b.jsonl", [{"type": "user", "message": {"content": [{"type": "tool_result"}]}}])
    codex_meta_only = _write(tmp_path / "c.jsonl", [{"type": "session_meta", "payload": {"cwd": "/w"}}])

    assert session_scan.scan_record(operational, "claude").fields[2] is False
    assert session_scan.scan_record(textless, "claude").fields[2] is True
    assert session_scan.first_user_message(textless, "claude") is None
    assert session_scan.scan_record(codex_meta_only, "codex").fields[2] is False
    assert session_scan.scan_record(tmp_path / "missing.jsonl", "claude").fields[2] is None
    assert session_scan.has_user_message(textless, "claude") is True
    assert session_scan.has_user_message(codex_meta_only, "codex") is False


def test_summary_skips_runtime_inserted(tmp_path: pathlib.Path) -> None:
    claude_records = [
        {"type": "user", "isMeta": True, "cwd": "/work", "timestamp": "2026-09-01", "message": {"content": "メタ通知"}},
        {"type": "user", "message": {"content": "Base directory for this skill: /work"}},
        {"type": "user", "message": {"content": "本当の発話\n続き"}},
    ]
    codex_records = [
        {"type": "session_meta", "payload": {"cwd": "/work", "timestamp": "2026-09-01"}},
        {
            "type": "response_item",
            "payload": {"role": "user", "content": [{"text": "You are Codex, an agent based on GPT-6."}]},
        },
        {"type": "response_item", "payload": {"role": "user", "content": [{"text": "<skills_instructions>自動本文"}]}},
        {"type": "response_item", "payload": {"role": "user", "content": [{"text": "Codexの本当の発話"}]}},
    ]
    claude = _write(tmp_path / "claude.jsonl", claude_records)
    codex = _write(tmp_path / "codex.jsonl", codex_records)
    only_inserted = _write(tmp_path / "inserted.jsonl", claude_records[:2])

    assert session_scan.first_user_message(claude, "claude") == "本当の発話"
    assert session_scan.first_user_message(codex, "codex") == "Codexの本当の発話"
    assert session_scan.first_user_message(only_inserted, "claude") is None
    assert session_scan.scan_record(only_inserted, "claude").fields[2] is True
    assert session_scan.has_user_message(only_inserted, "claude") is True


def _count_parsed_lines(monkeypatch: typing.Any) -> list[str]:
    parsed: list[str] = []
    original = json.loads

    def counting_loads(text: typing.Any, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        parsed.append(text)
        return original(text, *args, **kwargs)

    decode = session_scan.decode_row

    def counting_decode(raw: bytes) -> dict[str, typing.Any] | None:
        parsed.append(raw.decode("utf-8").removesuffix("\n"))
        return decode(raw)

    monkeypatch.setattr(json, "loads", counting_loads)
    monkeypatch.setattr(session_scan, "decode_row", counting_decode)
    return parsed


_FILLER = {"type": "event_msg", "payload": {"type": "token_count", "info": {"total": 1}}}


def test_scan_parses_only_relevant_lines(tmp_path: pathlib.Path, monkeypatch: typing.Any) -> None:
    records = [
        {"type": "session_meta", "payload": {"cwd": "/work", "timestamp": "2026-09-01T00:00:00Z"}},
        {"type": "response_item", "payload": {"role": "user", "content": [{"text": "<skills_instructions>自動本文"}]}},
        *([_FILLER] * 5),
        {"type": "response_item", "payload": {"type": "function_call", "name": "mcp__agents_server__start", "call_id": "c1"}},
        {
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": "c1", "output": '{"session_id": "child-1"}'},
        },
        *([_FILLER] * 5),
    ]
    path = _write(tmp_path / "codex.jsonl", records)
    filler_line = json.dumps(_FILLER, ensure_ascii=False)
    parsed = _count_parsed_lines(monkeypatch)

    scan = session_scan.scan_record(path, "codex")

    assert scan.fields == ("/work", "2026-09-01T00:00:00Z", True, None)
    assert scan.delegated_ids == frozenset({"child-1"})
    assert filler_line not in parsed

    assert len(parsed) == 5


def test_scan_record_returns_same_values_as_separate_reads(tmp_path: pathlib.Path) -> None:
    claude = _write(
        tmp_path / "claude.jsonl",
        [
            {"type": "user", "cwd": "/w", "timestamp": "2026-09-01", "message": {"content": "親の発話\n続き"}},
            *([{"type": "assistant", "message": {"content": [{"type": "text", "text": "応答"}]}}] * 3),
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "id": "s1", "name": "mcp__plugin_agent-toolkit_agents_server__start"}]
                },
            },
            {
                "type": "user",
                "toolUseResult": {"session_id": "child-a"},
                "mcpMeta": {"structuredContent": {"excluded_candidates": [{"session_id": "child-b"}]}},
                "message": {"content": [{"type": "tool_result", "tool_use_id": "s1"}]},
            },
        ],
    )
    codex = _write(
        tmp_path / "codex.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "cwd": "/c",
                    "timestamp": "2026-09-02",
                    "source": {"subagent": {"thread_spawn": {"parent_thread_id": "p"}}},
                },
            },
            {
                "type": "session_meta",
                "payload": {"cwd": "/other", "source": {"subagent": {"thread_spawn": {"parent_thread_id": "q"}}}},
            },
            {"type": "response_item", "payload": {"role": "user", "content": [{"text": "Codexの発話"}]}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "McpToolCall",
                        "server": "agents_server",
                        "tool": "start",
                        "result": {"threadId": "child-c"},
                    },
                },
            },
        ],
    )

    claude_scan = session_scan.scan_record(claude, "claude")
    codex_scan = session_scan.scan_record(codex, "codex")

    assert claude_scan.fields == ("/w", "2026-09-01", True, None)
    assert claude_scan.delegated_ids == frozenset({"child-a", "child-b"})
    assert codex_scan.fields == ("/c", "2026-09-02", True, "p")
    assert codex_scan.delegated_ids == frozenset({"child-c"})
    missing = session_scan.scan_record(tmp_path / "missing.jsonl", "claude")
    assert (missing.fields[2], missing.delegated_ids) == (None, frozenset())


def test_has_user_message_skips_lines_without_user(tmp_path: pathlib.Path, monkeypatch: typing.Any) -> None:
    without_user = _write(tmp_path / "a.jsonl", [{"type": "session_meta", "payload": {"cwd": "/w"}}, _FILLER, _FILLER])
    with_user = _write(tmp_path / "b.jsonl", [_FILLER, {"type": "response_item", "payload": {"role": "user", "content": []}}])
    parsed = _count_parsed_lines(monkeypatch)

    assert session_scan.has_user_message(without_user, "codex") is False
    assert session_scan.has_user_message(with_user, "codex") is True
    assert len(parsed) == 1


def test_first_message_is_found_after_a_textless_user_record(tmp_path: pathlib.Path) -> None:
    claude = _write(
        tmp_path / "claude.jsonl",
        [
            {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
            {"type": "user", "message": {"content": "後の発話"}},
        ],
    )
    codex = _write(
        tmp_path / "codex.jsonl",
        [
            {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_image"}]}},
            {"type": "response_item", "payload": {"role": "user", "content": [{"text": "後の発話"}]}},
        ],
    )
    assert session_scan.first_user_message(claude, "claude") == "後の発話"
    assert session_scan.first_user_message(codex, "codex") == "後の発話"
