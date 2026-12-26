from __future__ import annotations

import argparse
import datetime
import io
import json
import os
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import commands, shared_layout
from agent_toolkit._atk import session_record_format
from agent_toolkit._common import display_time, state_paths
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing.agents_server_commands_support import _LONG_REPLY, _write_jsonl, _write_mixed_claude_record


def _shown(second: int) -> str:
    return display_time.format_display_time(datetime.datetime(2026, 9, 24, 0, 0, second, tzinfo=datetime.UTC), seconds=True)


def test_agents_logs_reads_claude_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "projects" / "sample"
    project.mkdir(parents=True)
    (project / "session-1.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-09-24T00:00:00Z",
                "message": {"content": [{"type": "text", "text": "調査して"}]},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "session-1"])

    assert f"[{_shown(0)}] user: 調査して" in capsys.readouterr().out


def test_agents_logs_markdown_keeps_turns_and_tool_result_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "projects" / "sample" / "session-1.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "user",
                "timestamp": "2026-09-24T00:00:00Z",
                "sessionId": "session-1",
                "cwd": "/work/sample",
                "gitBranch": "develop",
                "slug": "調査記録",
                "message": {"content": [{"type": "text", "text": "調査して"}]},
            },
            {
                "type": "assistant",
                "timestamp": "2026-09-24T00:00:01Z",
                "message": {
                    "content": [
                        {"type": "text", "text": "調べます"},
                        {"type": "thinking", "thinking": "確認中"},
                        {"type": "tool_use", "id": "toolu_a", "name": "Bash", "input": {"command": "echo hi"}},
                    ]
                },
            },
            {
                "type": "user",
                "timestamp": "2026-09-24T00:00:02Z",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_a", "content": [{"text": "hi"}]}]},
            },
        ],
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "session-1", "--format", "markdown"])
    output = capsys.readouterr().out
    assert "# Session: 調査記録" in output
    assert "| セッションID | session-1 |" in output
    assert "| ブランチ | develop |" in output
    start, end = (
        display_time.format_display_time(datetime.datetime(2026, 9, 24, 0, 0, second, tzinfo=datetime.UTC), seconds=True)
        for second in (0, 2)
    )
    assert f"| 期間 | {start} 〜 {end} |" in output
    assert "## Human\n\n調査して" in output
    assert "## Assistant\n\n調べます" in output
    assert "<summary>Tool: Bash" in output
    assert "**Result:**\n\n```\nhi\n```" in output
    assert "<summary>Thinking</summary>" not in output

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "session-1", "--format", "markdown", "--include-thinking", "--no-tool-details"])
    concise = capsys.readouterr().out
    assert "<summary>Thinking</summary>" in concise
    assert "> Tool: Bash" in concise
    assert "**Result:**" not in concise


def test_agents_logs_markdown_renders_codex_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    thread_id = "55555555-5555-4555-8555-555555555555"
    path = tmp_path / "sessions" / "2026" / "09" / "24" / f"rollout-2026-09-24T00-00-00-{thread_id}.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "session_meta",
                "timestamp": "2026-09-24T00:00:00Z",
                "payload": {"cwd": "/work/codex", "timestamp": "2026-09-24T00:00:00Z", "git": {"branch": "develop"}},
            },
            {
                "type": "response_item",
                "timestamp": "2026-09-24T00:00:01Z",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "調査して"}]},
            },
            {
                "type": "response_item",
                "timestamp": "2026-09-24T00:00:02Z",
                "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "調べます"}]},
            },
            {
                "type": "response_item",
                "timestamp": "2026-09-24T00:00:03Z",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "call_id": "call-1",
                    "arguments": '{"command": "echo hi"}',
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-09-24T00:00:04Z",
                "payload": {"type": "function_call_output", "call_id": "call-1", "output": "hi"},
            },
        ],
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", thread_id, "--format", "markdown"])
    output = capsys.readouterr().out
    assert "| プロジェクト | /work/codex |" in output
    assert "| ブランチ | develop |" in output
    assert "## Human\n\n調査して" in output
    assert "## Assistant\n\n調べます" in output
    assert "<summary>Tool: shell</summary>" in output
    assert "**Result:**\n\n```\nhi\n```" in output


def test_agents_logs_reads_subagent_and_appends_it_to_parent_markdown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent = tmp_path / "projects" / "sample" / "parent.jsonl"
    _write_jsonl(parent, [{"type": "user", "timestamp": "2026-09-24T00:00:00Z", "message": {"content": "親の依頼"}}])
    child_id = "agent-a7157f79d55caab81"
    child = parent.with_suffix("") / "subagents" / f"{child_id}.jsonl"
    _write_jsonl(child, [{"type": "user", "timestamp": "2026-09-24T00:00:01Z", "message": {"content": "子の依頼"}}])
    child.with_name(f"{child_id}.meta.json").write_text(
        json.dumps({"description": "記録調査", "agentType": "Explore"}), encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", child_id])
    assert "子の依頼" in capsys.readouterr().out

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "parent", "--format", "markdown", "--include-subagents"])
    output = capsys.readouterr().out
    assert "## Subagent: 記録調査" in output
    assert "Type: Explore" in output
    assert "### Human\n\n子の依頼" in output


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["one", "--all"],
        ["one", "--project-dir", "/work"],
        ["one", "--latest", "1"],
        ["one", "--format", "markdown", "--follow"],
        ["--all", "--format", "markdown", "--follow"],
        ["one", "--include-thinking"],
    ],
)
def test_agents_logs_rejects_incompatible_scopes(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="2"):
        atk.main(["agents", "logs", *argv])
    error = capsys.readouterr().err
    assert "error:" in error
    assert f"\n{NEXT_ACTION_PREFIX}" in error


@pytest.mark.parametrize("name", ["sample", "under_score 1.0", "日本語"])
def test_agents_logs_bulk_export_filters_projects_and_preserves_existing_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    project = tmp_path / "work" / name
    encoded = "".join(char if char.isascii() and char.isalnum() else "-" for char in str(project))
    claude_root = tmp_path / "claude" / "projects" / encoded
    for session in ("claude-a", "claude-b"):
        _write_jsonl(
            claude_root / f"{session}.jsonl",
            [{"type": "user", "timestamp": "2026-09-24T00:00:00Z", "cwd": str(project), "message": {"content": session}}],
        )
    for day, cwd in (("25", str(project)), ("26", "/other")):
        thread_id = f"55555555-5555-4555-8555-5555555555{day}"
        path = tmp_path / "codex" / "sessions" / "2026" / "09" / day / f"rollout-2026-09-{day}T00-00-00-{thread_id}.jsonl"
        _write_jsonl(
            path,
            [
                {"type": "session_meta", "timestamp": f"2026-09-{day}T00:00:00Z", "payload": {"cwd": cwd}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": cwd}]}},
            ],
        )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    output_dir = tmp_path / "exports"

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "--all", "--format", "markdown", "--output-dir", str(output_dir)])
    assert len(list(output_dir.glob("*.md"))) == 4
    stamp = datetime.datetime.fromisoformat("2026-09-24T00:00:00Z").astimezone().strftime("%Y%m%d_%H%M%S")
    assert (output_dir / f"{stamp}.md").is_file()
    assert len(list(output_dir.glob(f"{stamp}_*.md"))) == 1
    first_contents = {path.name: path.read_text(encoding="utf-8") for path in output_dir.glob("*.md")}
    capsys.readouterr()

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "--project-dir", str(project), "--latest", "1", "--format", "markdown"])
    selected = capsys.readouterr().out
    assert "/work" in selected
    assert "2026-09-25" in selected
    assert "2026-09-26" not in selected
    assert "claude-a" not in selected

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "--project-dir", str(project)])
    selected = capsys.readouterr().out
    assert "claude-a" in selected and "claude-b" in selected

    with pytest.raises(SystemExit, match="2"):
        atk.main(["agents", "logs", "--all", "--format", "markdown", "--output-dir", str(output_dir)])
    assert "--output-dir" in capsys.readouterr().err.split(NEXT_ACTION_PREFIX, 1)[1]
    assert {path.name: path.read_text(encoding="utf-8") for path in output_dir.glob("*.md")} == first_contents


def test_agents_logs_reports_missing_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    for argv in (["missing"], ["missing", "--format", "markdown"]):
        with pytest.raises(SystemExit, match="2"):
            atk.main(["agents", "logs", *argv])

        error = capsys.readouterr().err
        assert "missing" in error
        assert "atk agents list --include-terminated" in error.split(NEXT_ACTION_PREFIX, 1)[1]


def test_agents_logs_shows_first_of_ambiguous_codex_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    thread_id = "55555555-5555-4555-8555-555555555555"
    for day, text in (("01", "先頭の記録"), ("02", "後続の記録")):
        rollout = tmp_path / "sessions" / "2026" / "09" / day / f"rollout-2026-09-{day}T00-00-00-{thread_id}.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text(
            json.dumps(
                {
                    "type": "response_item",
                    "timestamp": f"2026-09-{day}T00:00:00Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", thread_id])

    output = capsys.readouterr().out
    assert "先頭の記録" in output
    assert "後続の記録" not in output


def test_agents_logs_reads_and_follows_antigravity_events(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    path = shared_layout.session_log_path("root-1", "agy-1", tmp_path)
    path.parent.mkdir(parents=True)
    records = [
        {"event": "init", "conversation_id": "agy-1"},
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "agy-1",
                "step_index": 1,
                "step_type": "agent_response",
                "state": "DONE",
                "text_delta": "保存済みの応答",
            },
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    sleeps = 0

    def append_then_stop(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            with path.open("a", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(
                        {
                            "event": "step_update",
                            "step_update": {
                                "conversation_id": "agy-1",
                                "step_index": 2,
                                "step_type": "agent_response",
                                "state": "DONE",
                                "text_delta": "調査中",
                            },
                        }
                    )
                    + "\n"
                )
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(commands.time, "sleep", append_then_stop)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "agy-1", "--follow"])

    captured = capsys.readouterr()
    assert captured.out == "[-] assistant: 保存済みの応答\n\n[-] assistant: 調査中\n\n"
    assert not captured.err
    assert sleeps == 2


@pytest.mark.parametrize("argv", [["session-1"], ["--all"]], ids=["single", "bulk"])
def test_logs_text_default_follows_conversation_with_blank_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    _write_mixed_claude_record(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", *argv])

    output = capsys.readouterr().out
    clipped = "長" * session_record_format.SUMMARY_TEXT_LIMIT + session_record_format.OMISSION_MARK
    items = [
        f"[{_shown(0)}] user: 調査して",
        f"[{_shown(3)}] tool_result: 失敗した出力",
        f"[{_shown(4)}] assistant: {clipped}",
    ]
    assert output.endswith("\n\n".join(items) + "\n\n")
    for omitted in ("思考の本文", "tool_call", "成功した出力", _LONG_REPLY):
        assert omitted not in output


def test_logs_verbose_keeps_current_events_with_blank_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_mixed_claude_record(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "session-1", "--verbose"])

    items = [
        f"[{_shown(0)}] user: 調査して",
        f"[{_shown(1)}] thinking: 思考の本文",
        f"[{_shown(1)}] tool_call: Bash",
        f"[{_shown(2)}] tool_result: 成功した出力",
        f"[{_shown(3)}] tool_result: 失敗した出力",
        f"[{_shown(4)}] assistant: {_LONG_REPLY}",
    ]
    assert capsys.readouterr().out == "\n\n".join(items) + "\n\n"


def test_logs_follow_uses_conversation_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_mixed_claude_record(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    def stop(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(commands.time, "sleep", stop)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "session-1", "--follow"])

    output = capsys.readouterr().out
    assert output.startswith(f"[{_shown(0)}] user: 調査して\n\n[{_shown(3)}] tool_result: 失敗した出力\n\n")
    assert "思考の本文" not in output and "成功した出力" not in output


def test_a_reader_that_closes_early_is_not_an_unreadable_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class Closed(io.StringIO):
        def write(self, _text: str) -> int:
            raise BrokenPipeError

    _write_mixed_claude_record(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdout", Closed())

    with pytest.raises(BrokenPipeError):
        atk.main(["agents", "logs", "session-1"])
    assert "読めません" not in capsys.readouterr().err


def test_logs_verbose_rejects_markdown(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="2"):
        atk.main(["agents", "logs", "session-1", "--format", "markdown", "--verbose"])
    error = capsys.readouterr().err
    assert "--verboseはtext形式でだけ使える" in error


@pytest.mark.skipif(os.name == "nt", reason="Windowsの実パスは一括出力の試験が使う")
def test_agents_logs_finds_a_project_named_with_windows_separators(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.chdir("/")
    _write_jsonl(
        tmp_path / "claude" / "projects" / "-C--work-my-app" / "session-1.jsonl",
        [{"type": "user", "timestamp": "2026-09-24T00:00:00Z", "message": {"content": "Windowsの依頼"}}],
    )
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "--project-dir", r"C:\work\my_app"])
    assert "Windowsの依頼" in capsys.readouterr().out


def test_agents_logs_shows_the_last_line_without_a_newline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "projects" / "sample" / "session-1.jsonl"
    _write_jsonl(
        path,
        [
            {"type": "user", "timestamp": f"2026-09-24T00:00:0{index}Z", "message": {"content": text}}
            for index, text in enumerate(("最初の依頼", "最後の依頼"))
        ],
    )
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "session-1"])
    output = capsys.readouterr().out
    assert output.count("最初の依頼") == 1 and output.count("最後の依頼") == 1

    path.write_bytes(path.read_bytes()[:-5])
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "logs", "session-1"])
    captured = capsys.readouterr()
    assert "最初の依頼" in captured.out and "最後の依頼" not in captured.out
    assert "解析できない行" not in captured.err, "書きかけの行を壊れた記録として案内しない"
    for argv in (["session-1", "--format", "markdown"], ["--all"]):
        with pytest.raises(SystemExit, match="0"):
            atk.main(["agents", "logs", *argv])
        captured = capsys.readouterr()
        assert "最初の依頼" in captured.out and "解析できない行" not in captured.err


def _claude_record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = tmp_path / "projects" / "sample" / "session-1.jsonl"
    record = {"type": "user", "timestamp": "2026-09-24T00:00:00Z", "message": {"content": "調査して"}}
    _write_jsonl(path, [record])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    return path


@pytest.mark.parametrize("option", ["--verbose", "--follow"])
def test_agents_logs_closed_output_is_not_an_unreadable_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    _claude_record(tmp_path, monkeypatch)
    parser = argparse.ArgumentParser()
    commands.build_parser(parser)
    args = parser.parse_args(["logs", "session-1", option])

    def closed(*_args: object, **_kwargs: object) -> None:
        raise BrokenPipeError(32, "Broken pipe")

    with monkeypatch.context() as patched:
        patched.setattr(commands, "print", closed, raising=False)
        with pytest.raises(BrokenPipeError):
            commands.dispatch(args, environment={})

    assert not capsys.readouterr().err


def test_agents_logs_reports_unreadable_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _claude_record(tmp_path, monkeypatch)
    original = pathlib.Path.open

    def denied(self: pathlib.Path, *args: Any, **kwargs: Any) -> Any:
        if self == record and args[:1] == ("rb",):
            raise PermissionError(13, "denied", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", denied)
    with pytest.raises(SystemExit, match="2"):
        atk.main(["agents", "logs", "session-1", "--verbose"])

    error = capsys.readouterr().err
    assert "セッションの記録を読めません: session-1" in error
    assert NEXT_ACTION_PREFIX in error
