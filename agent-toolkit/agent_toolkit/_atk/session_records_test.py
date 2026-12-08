"""agent-toolkit/agent_toolkit/_atk/session_records.py のテスト。

保存済みセッション記録の走査・デコード・マーカー判定・本文抽出の各公開関数を検証する。
"""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from agent_toolkit._atk import run_skill_execution, session_record_format, session_records
from agent_toolkit._atk.wi.constants import PROCESS_LOOP_GOAL_BODY
from agent_toolkit._common import automated_prompt, display_time, message_format, skill_modes


def _legacy_loop_goal() -> str:
    """撤去した旧オーケストレーターが起動時に渡した目的文。過去の記録を判別できることを確かめる。  pyfltr: allow-comment"""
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


def _claude_tool_result_record(content: str) -> dict[str, object]:
    return {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": content}]},
    }


def _claude_bash_record(command: str, tool_name: str = "Bash") -> dict[str, object]:
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "x", "name": tool_name, "input": {"command": command}}],
        },
    }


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


class TestCandidatePaths:
    def test_lists_claude_and_codex_records(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        claude_home = tmp_path / "claude"
        codex_home = tmp_path / "codex"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        claude_path = claude_home / "projects" / "-target" / "main.jsonl"
        codex_path = codex_home / "sessions" / "2026" / "09" / "07" / "rollout-x-00000000-0000-0000-0000-000000000001.jsonl"
        _write_record(claude_path, [_claude_user_text_record("hello")])
        _write_record(codex_path, [_claude_user_text_record("hello")])

        results = sorted(session_records.candidate_paths(), key=lambda item: item[1])

        assert results == [
            (claude_path, "claude", "main"),
            (codex_path, "codex", "00000000-0000-0000-0000-000000000001"),
        ]


class TestParsedRecords:
    def test_skips_malformed_lines(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(path, ["not-json", _claude_user_text_record("hello")])

        assert list(session_record_format.parsed_records(path)) == [_claude_user_text_record("hello")]

    @pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
    @pytest.mark.parametrize("ending", ["\n", "\r\n"])
    @pytest.mark.parametrize("trailing", ["", "\n"])
    def test_parse_records_uses_lf_boundaries(self, separator: str, ending: str, trailing: str) -> None:
        records = [_claude_user_text_record(f"前{separator}後"), _claude_assistant_text_record("回答")]
        text = ending.join(["", *(json.dumps(record, ensure_ascii=False) for record in records), ""])
        assert session_record_format.parse_records(text + trailing) == (records, 0)
        assert session_record_format.parse_records(text + ending + "{broken") == (records, 1)


class TestInvokedProcessWi:
    @pytest.mark.parametrize(
        ("marker", "expected"),
        [
            (f"Launching skill: {skill_modes.PROCESS_WI}", True),
            (f"Launching skill: {skill_modes.PROCESS_WI} all-repos", True),
            ("Launching skill: agent-toolkit:process-wi-all-repos", True),
            (f"Launching skill: {skill_modes.PROCESS_WI} all-repos extra", False),
            (f"説明: Launching skill: {skill_modes.PROCESS_WI} all-repos", False),
        ],
    )
    def test_claude_marker_detected(self, tmp_path: pathlib.Path, marker: str, expected: bool) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(path, [_claude_tool_result_record(marker)])

        assert session_records.invoked_process_wi(path, "claude") is expected

    def test_codex_prompt_contained_in_larger_text_is_detected(self, tmp_path: pathlib.Path) -> None:
        """Codexの起動判定は包含で行う。

        確定した現象: 最初のプロンプトの完全一致条件は、実記録2169件へ適用しても0件だった
        （2026年9月10日に実物を確認。監査記録にある同じ事象の記録を参照）。
        期待する契約: `atk wi process-loop`がCodexへ渡す最初のプロンプトを含むuser役
        レコードを持つセッションを候補とする。
        直接的原因: 記録される`text`は実行環境が挿入する前置き
        （``# AGENTS.md instructions``または``<recommended_plugins>``で始まる）を含むため、
        完全一致では成立しない。
        """
        path = tmp_path / "records.jsonl"
        _write_record(
            path,
            [
                _codex_message_record(
                    role="user",
                    item_type="input_text",
                    text=f"# AGENTS.md instructions\n以下略\n/goal `{skill_modes.PROCESS_WI}`を完遂してください。",
                )
            ],
        )

        assert session_records.invoked_process_wi(path, "codex") is True

    def test_codex_preamble_only_record_does_not_match(self, tmp_path: pathlib.Path) -> None:
        """前置きだけを含む最初のuser役レコードは起動判定へ寄与しない。

        確定した現象: 最初のuser役レコードの本文は実行環境が挿入する前置きであり、
        最初のプロンプト本文を含まない（2026年9月10日に実物を確認）。
        期待する契約: 判定は本文の包含だけで行う。
        直接的原因: 包含判定へ改めても、前置き文字列自体には最初のプロンプト本文が
        現れないため、位置によらず誤って真とはならない。
        """
        path = tmp_path / "records.jsonl"
        _write_record(
            path,
            [_codex_message_record(role="user", item_type="input_text", text="# AGENTS.md instructions\n以下略")],
        )

        assert session_records.invoked_process_wi(path, "codex") is False

    @pytest.mark.parametrize("engine", ["codex", "agy"])
    @pytest.mark.parametrize("role", ["user", "assistant"])
    def test_process_loop_goal_is_detected_only_as_input(self, tmp_path: pathlib.Path, engine: str, role: str) -> None:
        text = "# AGENTS.md instructions\n" + _legacy_loop_goal()
        record = (
            _codex_message_record(role=role, item_type="input_text", text=text)
            if engine == "codex"
            else {
                "step_index": 0,
                "source": "USER_EXPLICIT" if role == "user" else "MODEL",
                "type": "USER_INPUT" if role == "user" else "PLANNER_RESPONSE",
                "content": text,
            }
        )
        path = tmp_path / "records.jsonl"
        _write_record(path, [record])
        assert session_records.invoked_process_wi(path, engine) is (role == "user")

    def test_missing_marker_returns_false(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(path, [_claude_user_text_record("通常の入力")])

        assert session_records.invoked_process_wi(path, "claude") is False

    @pytest.mark.parametrize("content", ["string", "text"])
    @pytest.mark.parametrize("prompt", ["process-loop", "run-skill", "legacy-loop"])
    def test_claude_goal_is_detected(self, tmp_path: pathlib.Path, content: str, prompt: str) -> None:
        """入口`atk-mode`へ移した後の目的文と、移す前の常駐の目的文を、Claude Codeの記録でも起動として判別する。"""
        text = {
            "process-loop": _legacy_loop_goal(),
            "run-skill": run_skill_execution.build_goal(skill_modes.PROCESS_WI, "single-lane"),
            "legacy-loop": "/goal " + PROCESS_LOOP_GOAL_BODY,
        }[prompt]
        record = (
            {"type": "user", "message": {"role": "user", "content": text}}
            if content == "string"
            else _claude_user_text_record(text)
        )
        path = tmp_path / "records.jsonl"
        _write_record(path, [record])
        assert session_records.invoked_process_wi(path, "claude") is True

    @pytest.mark.parametrize(
        ("tool_input", "expected"),
        [
            ({"skill": "agent-toolkit:atk-mode", "args": "process-wi all-repos"}, True),
            ({"skill": "atk-mode", "args": "process-wi"}, True),
            ({"skill": skill_modes.PROCESS_WI}, True),
            ({"skill": "agent-toolkit:atk-mode", "args": "add-awi-by-user process-wi"}, False),
            ({"skill": "agent-toolkit:atk-mode"}, False),
        ],
    )
    def test_claude_entry_skill_launch_is_detected(self, tmp_path: pathlib.Path, tool_input: dict, expected: bool) -> None:
        record = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "x", "name": "Skill", "input": tool_input}],
            },
        }
        path = tmp_path / "records.jsonl"
        _write_record(path, [record, _claude_tool_result_record("Launching skill: agent-toolkit:atk-mode")])
        assert session_records.invoked_process_wi(path, "claude") is expected

    def test_codex_run_skill_goal_is_detected(self, tmp_path: pathlib.Path) -> None:
        """`atk run-skill`が渡す目的文の作業の起動の文を、Codexの記録でも起動として判別する。"""
        text = "# AGENTS.md instructions\n" + run_skill_execution.build_goal(skill_modes.PROCESS_WI, None)
        path = tmp_path / "records.jsonl"
        _write_record(path, [_codex_message_record(role="user", item_type="input_text", text=text)])
        assert session_records.invoked_process_wi(path, "codex") is True


class TestExitSessionReached:
    @pytest.mark.parametrize(
        ("record", "expected"),
        [
            (_claude_tool_result_record("Launching skill: agent-toolkit:exit-session"), True),
            (_claude_user_text_record("通常の入力"), False),
        ],
    )
    def test_claude_skill_marker(self, tmp_path: pathlib.Path, record: dict[str, object], expected: bool) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(path, [record])

        assert session_records.exit_session_reached(path, "claude") is expected

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("atk agents-exit-session", True),
            ("atk agents-exit-session 2>&1", True),
            ("atk agents-exit-session --x", False),
            ("C:/x/atk.cmd agents-exit-session", True),
            (r"'C:\x\atk.py' agents-exit-session", True),
            (r"& 'C:\x\atk.cmd' agents-exit-session", True),
            ("echo 'atk agents-exit-session'", False),
            # 引用した演算子はデータであり、実際の連結の後ろにある終了CLIだけを実行として扱う。
            ("echo 'ready; atk agents-exit-session'", False),
            ("true && atk agents-exit-session", True),
        ],
    )
    @pytest.mark.parametrize("tool_name", ["Bash", "PowerShell"])
    def test_claude_cli_response_is_detected(
        self, tmp_path: pathlib.Path, command: str, expected: bool, tool_name: str
    ) -> None:
        path = tmp_path / "records.jsonl"
        call = _claude_bash_record(command, tool_name)
        _write_record(
            path,
            [
                call,
                _claude_tool_result_record('{"exit_session_invoked":true,"status":"unsupported"}'),
            ],
        )

        assert session_records.exit_session_reached(path, "claude") is expected

    @pytest.mark.parametrize(
        ("stdout", "expected"),
        [
            ('{"exit_session_invoked":true,"status":"exit_requested"}', True),
            ("失敗: 対話CLIを識別できない", False),
        ],
    )
    def test_claude_code_mode_empty_tool_result_reads_tool_use_result_stdout(
        self, tmp_path: pathlib.Path, stdout: str, expected: bool
    ) -> None:
        path = tmp_path / "records.jsonl"
        result = _claude_tool_result_record("")
        result["toolUseResult"] = {"stdout": stdout, "stderr": ""}
        _write_record(path, [_claude_bash_record("atk agents-exit-session"), result])

        assert session_records.exit_session_reached(path, "claude") is expected

    @pytest.mark.parametrize("command", ["atk agents-exit-session", "atk agents-exit-session 2>&1"])
    def test_codex_cli_response_is_detected(self, tmp_path: pathlib.Path, command: str) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(
            path,
            [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "call_id": "call-x",
                        "arguments": json.dumps({"cmd": command}),
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "call-x",
                        "output": '{"exit_session_invoked":true,"status":"unsupported"}',
                    },
                },
            ],
        )

        assert session_records.exit_session_reached(path, "codex") is True

    def test_codex_unknown_record_shape_is_none(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(path, [_claude_tool_result_record("Launching skill: agent-toolkit:exit-session")])

        assert session_records.exit_session_reached(path, "codex") is None


class TestTextExcerpts:
    def test_claude_first_user_input_skips_tool_result(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(
            path,
            [
                _claude_tool_result_record(f"Launching skill: {skill_modes.PROCESS_WI}"),
                _claude_user_text_record("最初の入力です"),
                _claude_user_text_record("2番目の入力です"),
            ],
        )

        assert session_records.first_user_input(path, "claude") == "最初の入力です"

    def test_claude_last_agent_message_picks_latest(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(
            path,
            [
                _claude_assistant_text_record("最初の発言"),
                _claude_assistant_text_record("最後の発言"),
            ],
        )

        assert session_records.last_agent_message(path, "claude") == "最後の発言"

    def test_excerpt_replaces_newlines_and_truncates(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        long_text = "a" * 250
        _write_record(path, [_claude_user_text_record(f"1行目\n2行目\n{long_text}")])

        result = session_records.first_user_input(path, "claude")

        assert "\n" not in result
        assert len(result) == 200

    def test_codex_first_user_input_and_last_agent_message(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(
            path,
            [
                _codex_message_record(role="user", item_type="input_text", text="最初の入力"),
                _codex_message_record(role="assistant", item_type="output_text", text="最初の発言"),
                _codex_message_record(role="assistant", item_type="output_text", text="最後の発言"),
            ],
        )

        assert session_records.first_user_input(path, "codex") == "最初の入力"
        assert session_records.last_agent_message(path, "codex") == "最後の発言"

    def test_missing_text_returns_empty_string(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(path, [{"type": "user", "message": {"role": "user", "content": []}}])

        assert session_records.first_user_input(path, "claude") == ""
        assert session_records.last_agent_message(path, "claude") == ""


class TestFormatModifiedAt:
    def test_returns_local_display_time(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "records.jsonl"
        _write_record(path, [_claude_user_text_record("hello")], modified_at=1_700_000_000)

        result = session_records.format_modified_at(path)

        assert result == display_time.format_display_time(1_700_000_000)
