from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess

import pytest
import session_review_evidence as evidence
import session_review_prepare as prepare
import session_review_state
from agent_toolkit._common import agents_db, response_language_check, session_review
from agent_toolkit._testing import git_repository, legacy_registry
from agent_toolkit._testing import session_evidence_support as support
from agent_toolkit._testing.session_review_prepare_support import (
    _BACKGROUND_OUTPUT_NOTICE,
    _FIXED_NOW,
    _work_dir,
    _write_claude_transcript,
)
from agent_toolkit._testing.session_review_prepare_support import _isolate_failure_ledger as _isolate_failure_ledger


@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
@pytest.mark.cpu_limit(
    2.5,
    reason=(
        "3エンジンの登録IDから4000反復本文の実記録を解決し、公開prepareのwindow文書を確認する（Linux CI CPU合計最大1.047秒）。"
    ),
)
def test_agents_session_id_resolves_conversation(tmp_path, monkeypatch, capsys, engine):
    session_id = "019a0000-1111-7222-8333-444444444444"
    text = "調査した結果。" * 4000
    if engine == "claude":
        home = tmp_path / "claude"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
        path = home / "projects/project" / f"{session_id}.jsonl"
        entries = [support.timestamped_entry("2026-09-06T12:00:00Z", text)]
    elif engine == "agy":
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        path = tmp_path / "home/.gemini/antigravity-cli/brain" / session_id / ".system_generated/logs/transcript_full.jsonl"
        entries = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
                "created_at": "2026-09-06T12:00:00Z",
            }
        ]
    else:
        home = tmp_path / "codex"
        monkeypatch.setenv("CODEX_HOME", str(home))
        path = home / "sessions/2026/09/06" / f"rollout-2026-09-06T12-00-00-{session_id}.jsonl"
        entries = [
            support.codex_item(
                "2026-09-06T12:00:00Z", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
            )
        ]
    support.write_jsonl(path, entries)
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine=engine,
        cwd=str(tmp_path),
        model="test",
        effort="medium",
    )
    assert (
        prepare.main(
            [
                "--agents-session-id",
                session_id,
                "--work-dir",
                str(_work_dir(tmp_path)),
                "--conversation-only",
                "--conversation-window",
            ],
            now=_FIXED_NOW,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    conversation = pathlib.Path(result["conversation_path"]).read_bytes()
    assert len(conversation) == result["conversation_utf8_bytes"] <= 16000
    assert "調査した結果" in conversation.decode("utf-8")


def test_replaced_agent_names_the_conversations_left_unread(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    names = ["cccc-first", "bbbb-second", "aaaa-third"]
    for name in names:
        entries = [support.timestamped_entry("2026-09-06T12:00:00Z", f"{name}の依頼")]
        support.write_jsonl(tmp_path / "claude/projects/project" / f"{name}.jsonl", entries)
    columns = {"owner_root": "root", "owner_writer": "root.json", "cwd": "/", "plugin_root": "/", "launcher": "root"}
    launch = {"turn_seq": 1, "engine": "claude", "cwd": "/", "status": "completed", "launch_kind": "delegate"}
    row = {**launch, "model": None, "effort": None, "model_type": None}
    with agents_db.connect() as connection:
        agent_id = agents_db.adopt(connection, names[0], caller={}, resume={}, row=row, **columns)
        for name in names[1:]:
            agents_db.update(connection, agent_id, conv_id=name)

    work_dir = _work_dir(tmp_path)

    def read(identifier):
        arguments = ["--agents-session-id", identifier, "--work-dir", str(work_dir), "--conversation-only"]
        assert prepare.main(arguments, now=_FIXED_NOW) == 0
        output = capsys.readouterr()
        return pathlib.Path(json.loads(output.out)["conversation_path"]).read_text(encoding="utf-8"), output.err

    text, notice = read(agent_id)
    assert "aaaa-thirdの依頼" in text and "cccc-first, bbbb-second" in notice
    text, notice = read(names[0])
    assert "cccc-firstの依頼" in text and not notice


@pytest.mark.parametrize("session_id", ["unknown-session", "../invalid"])
def test_agents_session_id_unresolved_returns_next_action(session_id, capsys):
    assert prepare.main(["--agents-session-id", session_id, "--conversation-only", "--conversation-window"]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "次の操作:" in output.err and "atk agents show" in output.err


def test_resumed_review_keeps_two_boundaries_and_does_not_commit_interrupted_work(tmp_path, capsys):
    path = tmp_path / "same.jsonl"
    entries = [
        support.timestamped_entry("2026-09-06T12:00:01Z", "前の区間で確定した依頼"),
        support.timestamped_entry("2026-09-06T12:01:01Z", "最初の再開までの依頼"),
        support.timestamped_entry("2026-09-06T12:02:01Z", "二度目の再開までの依頼"),
        support.timestamped_entry("2026-09-06T12:03:01Z", "いま進めている新着"),
    ]
    support.write_jsonl(path, entries)
    payload = {"hook_event_name": "SessionStart", "session_id": path.stem, "transcript_path": str(path)}
    assert session_review.record(payload, host="claude")
    target = {"host": "claude", "session_id": path.stem}

    def prepared(label, minute):
        output = tmp_path / label
        output.mkdir()
        args = [
            "--transcript",
            str(path),
            "--work-dir",
            str(output),
            "--observation-boundary",
            f"2026-09-06T12:0{minute}:59Z",
        ]
        assert prepare.main(args, now=_FIXED_NOW) == 0
        result = json.loads(capsys.readouterr().out)
        saved = output / "prepare.json"
        session_review.write(saved, result)
        return saved, pathlib.Path(result["conversation_path"]).read_text(encoding="utf-8")

    def commit(saved):
        assert session_review_state.main(["complete", "--prepared", str(saved)]) == 0
        capsys.readouterr()

    seed, _ = prepared("seed", 0)
    commit(seed)
    prior = session_review.previous_scope(target)
    assert prior is not None
    before = prior.read_bytes()
    _, interrupted = prepared("interrupted", 1)
    assert prior.read_bytes() == before
    assert "最初の再開までの依頼" in interrupted and "二度目の再開までの依頼" not in interrupted
    first, restarted = prepared("restarted", 1)
    assert "最初の再開までの依頼" in restarted and "前の区間で確定した依頼" not in restarted
    commit(first)
    second, resumed = prepared("second", 2)
    assert "二度目の再開までの依頼" in resumed
    assert "最初の再開までの依頼" not in resumed and "いま進めている新着" not in resumed
    commit(second)
    _, latest = prepared("latest", 3)
    assert "いま進めている新着" in latest and "二度目の再開までの依頼" not in latest


def test_antigravity_resume_uses_its_own_completed_position(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    session_ids = ("019a0000-1111-7222-8333-444444444444", "019a0000-1111-7222-8333-555555555555")
    work = tmp_path / "work"
    work.mkdir()
    for sid in session_ids:
        path = home / ".gemini/antigravity-cli/brain" / sid / ".system_generated/logs/transcript_full.jsonl"
        support.write_jsonl(
            path,
            [
                {
                    "step_index": minute,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
                    "created_at": f"2026-09-06T12:0{minute}:01Z",
                }
                for minute, text in enumerate(("以前の区間", "次の区間", "いまの新着"))
            ],
        )

    def prepared(sid, minute):
        result = prepare.main(
            ["--agy-session-id", sid, "--observation-boundary", f"2026-09-06T12:0{minute}:59Z", "--work-dir", str(work)],
            now=_FIXED_NOW,
        )
        captured = capsys.readouterr()
        assert result == 0, captured.err
        prepared_json = json.loads(captured.out)
        assert (prepared_json["host"], prepared_json["session_id"]) == ("agy", sid)
        return prepared_json, pathlib.Path(prepared_json["conversation_path"]).read_text(encoding="utf-8")

    first, text = prepared(session_ids[0], 0)
    assert "以前の区間" in text and "次の区間" not in text
    saved = work / "prepare.json"
    session_review.write(saved, first)
    assert session_review_state.main(["complete", "--prepared", str(saved)]) == 0
    capsys.readouterr()
    assert session_review_state.main(["show", "--target", "agy", session_ids[0]]) == 0
    assert json.loads(capsys.readouterr().out)["processed_scope"]
    _, resumed = prepared(session_ids[0], 1)
    assert "次の区間" in resumed and "以前の区間" not in resumed and "いまの新着" not in resumed
    _, other = prepared(session_ids[1], 1)
    assert "次の区間" in other and "以前の区間" in other and "いまの新着" not in other


def test_the_same_failure_in_two_antigravity_conversations_is_repeated(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    session_ids = ("019a0000-1111-7222-8333-444444444444", "019a0000-1111-7222-8333-555555555555")
    results = []
    for option, sid in zip(("--agy-session-id", "--agents-session-id"), session_ids, strict=True):
        steps = [
            {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n依頼\n</USER_REQUEST>"},
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "atk wi grep"}}],
            },
            {"source": "MODEL", "type": "GENERIC", "status": "ERROR", "content": "Exit code 2\n失敗: 検索語がない"},
        ]
        support.write_jsonl(
            home / ".gemini/antigravity-cli/brain" / sid / ".system_generated/logs/transcript_full.jsonl",
            [{"step_index": step, "created_at": f"2026-09-06T12:00:0{step}Z", **entry} for step, entry in enumerate(steps)],
        )
        legacy_registry.publish(
            sid,
            state=legacy_registry.PublicationState.RESULT_COMPLETED,
            engine="agy",
            cwd=str(tmp_path),
            model="test",
            effort="medium",
        )
        work = tmp_path / sid
        work.mkdir()
        assert prepare.main([option, sid, "--work-dir", str(work)], now=_FIXED_NOW) == 0
        prepared = json.loads(capsys.readouterr().out)
        assert (prepared["host"], prepared["session_id"]) == ("agy", sid)
        timings = json.loads(pathlib.Path(prepared["hook_timings_path"]).read_text(encoding="utf-8"))
        assert timings["session_id"] == sid
        results.append(prepared)
    first, second = results
    assert first["excluded_counts"]["single-session-failure"] == 1
    assert "single-session-failure" not in second["excluded_counts"]
    index = pathlib.Path(second["review_index_path"]).read_text(encoding="utf-8").splitlines()
    assert [row["failure_session_count"] for row in map(json.loads, index) if row["failure_session_count"]] == [2]


def _hook_attachment(line_time: str, tool_use_id: str, notice: str) -> dict[str, object]:
    return {
        "type": "attachment",
        "timestamp": line_time,
        "attachment": {
            "type": "hook_additional_context",
            "hookName": "PreToolUse:Bash",
            "toolUseID": tool_use_id,
            "content": [notice],
        },
    }


def test_response_language_notices_are_excluded_from_candidates(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    opening = '<atk-auto source="pretooluse" kind="warn">'
    first_warning = f"{opening}{response_language_check.WARNING_BODY}判定対象の冒頭: 「I will run」</atk-auto>"
    repeated_strong_warning = (
        '<atk-auto source="response-language" kind="block">'
        f"{response_language_check.BLOCK_BODY}{response_language_check.WARNING_BODY}"
        "\nこの通知は同一セッションで3件目である。</atk-auto>"
    )
    other_source = f'<atk-auto source="posttooluse" kind="warn">{response_language_check.WARNING_BODY}</atk-auto>'
    entries = [
        {"type": "user", "timestamp": "2026-09-06T12:00:00Z", "message": {"role": "user", "content": "初期要求"}},
        {
            "type": "assistant",
            "timestamp": "2026-09-06T12:00:10Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Bash", "id": "toolu_a", "input": {"command": "ls"}}],
            },
        },
        _hook_attachment("2026-09-06T12:00:11Z", "toolu_a", first_warning),
        _hook_attachment("2026-09-06T12:00:12Z", "toolu_a", repeated_strong_warning),
        _hook_attachment("2026-09-06T12:00:13Z", "toolu_a", _BACKGROUND_OUTPUT_NOTICE),
        _hook_attachment("2026-09-06T12:00:14Z", "toolu_a", other_source),
    ]
    transcript = tmp_path / "22222222-3333-4444-5555-666666666666.jsonl"
    transcript.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    work_dir = _work_dir(tmp_path)

    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(work_dir)], now=_FIXED_NOW) == 0

    record = json.loads(capsys.readouterr().out)
    assert record["candidate_counts"] == {"hook-notice": 2}
    assert record["excluded_counts"]["response-language-notice"] == 2
    candidates = pathlib.Path(record["candidates_path"]).read_text(encoding="utf-8")
    assert "response-language-notice 2件" in candidates
    assert "未完了のバックグラウンドタスクが書き込む出力ファイルを読み取った" in candidates
    assert "r1:6" in candidates and "claude:22222222-3333-4444-5555-666666666666=メイン" in candidates
    assert "累計2回以上" not in candidates


def test_prepare_comparison_materials(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    entries = [{"type": "user", "message": {"role": "user", "content": "依頼"}}]
    body = "担当する作業の説明。" * 300
    calls = [
        (
            "mcp__plugin_agent-toolkit_agents_server__start",
            {"cwd": "/repo", "mode": "delegate", "model_type": "execute", "prompt": body},
        ),
        (
            "mcp__plugin_agent-toolkit_agents_server__start",
            {
                "cwd": "/repo",
                "subagent_md_path": "refine-prompt",
                "extra_params": {"対象プロンプト": "/inputs/task.md", "シナリオ": "なし"},
            },
        ),
        ("Read", {"file_path": "/rules/shared.md"}),
        ("Skill", {"skill": "agent-basics:search"}),
        ("Bash", {"command": "cat /rules/other.md"}),
    ]
    for index, (tool, inputs) in enumerate(calls):
        entries.extend(
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-09-06T12:00:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "name": tool,
                                "id": f"call-{index}",
                                "input": inputs,
                            }
                        ],
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": f"call-{index}",
                                "content": "記録した結果本文",
                            }
                        ],
                    },
                },
            ]
        )
    transcript = tmp_path / "comparison.jsonl"
    transcript.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    work = _work_dir(tmp_path)
    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(work)], now=_FIXED_NOW) == 0
    record = json.loads(capsys.readouterr().out)
    materials = [
        json.loads(line) for line in (work / "bundle" / "comparison-materials.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert materials[0]["observed_body_characters"] == len(body)
    assert materials[0]["input_form"] == "direct-body"
    assert materials[1]["input_form"] == "file-reference" and materials[1]["observed_body_characters"] is None
    assert materials[2]["target"] == {"file_path": "/rules/shared.md"}
    assert materials[2]["recorded_result_characters"] == len("記録した結果本文")
    assert materials[3]["target"] == {"skill": "agent-basics:search"}
    assert materials[4]["category"] == "opaque-command" and not materials[4]["target"]
    comparison = pathlib.Path(record["comparison_materials_path"]).read_text(encoding="utf-8")
    assert "claude:comparison:2" in comparison and "claude:comparison:3" in comparison
    assert "/inputs/task.md" in comparison and "/rules/shared.md" in comparison
    assert record["candidate_total"] == 0


@pytest.mark.parametrize(("count", "known_zero"), [(0, False), (1, False), (300, False), (300, True)])
@pytest.mark.cpu_limit(
    1.5,
    reason="容量境界を超える記録の代表選択・省略・全量照会を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大0.783秒。",
)
def test_comparison_index_capacity_and_counts(
    count: int, known_zero: bool, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = tmp_path / "comparison.jsonl"
    parent = [support.timestamped_entry("2026-09-06T12:00:00Z", "依頼")]
    children: dict[int, list[dict]] = {}
    expected: dict[tuple[str, int], tuple[dict, str | None]] = {}
    for index in range(count):
        owner = index % 10
        entries = children.setdefault(owner, [])
        tool, inputs = (
            ("Agent", {"prompt": f"委譲{index}:" + "本文" * (40000 if index == 0 else 300)}),
            ("Read", {"file_path": f"/rules/{index}/" + "長" * 300}),
            ("Bash", {"command": f"echo {index}:" + "命令" * 300}),
        )[index % 3]
        result: str | None = f"結果{index}:" + "原結果" * (300 + index)
        if known_zero:
            if tool == "Agent":
                inputs = {"prompt_file": "/task.md"} if index < 30 else {"prompt": ""}
            result = None if index < 30 else ""
        line = len(entries) + 1
        entries.append(support.claude_call("2026-09-06T12:00:01Z", f"call-{index}", tool, inputs))
        if result is not None:
            entries.append(support.claude_result("2026-09-06T12:00:02Z", f"call-{index}", result))
        expected[(f"claude:comparison/agent-child-{owner}", line)] = (inputs, result)
    support.write_jsonl(transcript, parent)
    for owner, entries in children.items():
        support.write_subagent(transcript.with_suffix("") / "subagents", f"agent-child-{owner}", entries)
    work = _work_dir(tmp_path)
    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(work)], now=_FIXED_NOW) == 0
    output = json.loads(capsys.readouterr().out)
    materials = [
        json.loads(line) for line in (work / "bundle/comparison-materials.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(materials) == count
    assert {(event["record"], event["line"]) for event in materials} == set(expected)
    document = pathlib.Path(output["comparison_materials_path"]).read_text(encoding="utf-8")
    assert len(document.encode("utf-8")) <= 32000
    shown: list[dict] = []
    omitted: list[dict] = []
    for event in materials:
        locator = f"{event['record']}:{event['line']}"
        (shown if f"入力={locator}、" in document else omitted).append(event)
        inputs, _ = expected[(event["record"], event["line"])]
        if any(len(value.encode("utf-8")) > 32000 for value in inputs.values()):
            assert len(event["summary"].encode("utf-8")) < 32000
        if "prompt" in inputs:
            assert event["observed_body_characters"] == len(inputs["prompt"])
        assert all(
            value[:100] in event["summary"] or value in json.dumps(event["target"], ensure_ascii=False)
            for value in inputs.values()
        )
    for category in ("delegation", "explicit-read", "opaque-command"):
        total = sum(event["category"] == category for event in materials)
        displayed = sum(event["category"] == category for event in shown)
        assert f"{category}: 全件{total}件、表示{displayed}件、省略{total - displayed}件" in document
    if count == 300:
        assert shown and omitted
        assert len({event["record"] for event in shown}) == 10
        for owner in {event["record"] for event in materials}:
            for category in ("delegation", "explicit-read", "opaque-command"):
                group = [event for event in materials if event["record"] == owner and event["category"] == category]
                displayed = [event for event in shown if event in group]
                assert displayed
                if known_zero:
                    assert all(event["recorded_result_characters"] == 0 for event in displayed)
                    assert any(event["recorded_result_characters"] is None for event in group)
                else:
                    quantities = {
                        event["line"]: max(len(values[0].get("prompt", "")), len(values[1] or ""))
                        for event in group
                        if (values := expected[(event["record"], event["line"])])
                    }
                    largest_line = min((-quantity, line) for line, quantity in quantities.items())[1]
                    assert any(event["line"] == largest_line for event in displayed)
        positions = [(record, int(line)) for record, line in re.findall(r"入力=([^、]+):(\d+)、", document)]
        assert positions == sorted(positions)
    for group in (shown, omitted):
        if not group:
            continue
        event = next((row for row in group if row["line"] != 1), group[0])
        inputs, result = expected[(event["record"], event["line"])]
        for line in (event["line"], event["result_line"]):
            if line is None:
                continue
            assert evidence.main([str(transcript), "--detail", f"{event['record']}:{line}"]) == 0
            details = [json.loads(row) for row in capsys.readouterr().out.splitlines()]
            rows = [row for row in details if row["kind"] == "detail"]
            if line == event["line"]:
                actual = next(row["input"] for row in rows if "input" in row)
                for key, text in inputs.items():
                    if len(text) > 8000:
                        assert actual[key].startswith(text[:1000])
                        assert any(row.get("omitted") for row in rows)
                    else:
                        assert actual[key] == text
            else:
                assert result is not None and result in "\n".join(str(row.get("text", "")) for row in rows)
    stats = pathlib.Path(output["stats_path"]).read_text(encoding="utf-8")
    guidance = next(line for line in stats.splitlines() if line.startswith("- 委譲入力の過剰・冗長:"))
    assert re.search(r"comparison-materials.md.*表示外.*comparison-materials.jsonl.*--detail", guidance)


@pytest.mark.parametrize("has_identifier", [False, True])
def test_prepare_unresolved_scope(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], *, has_identifier: bool) -> None:
    result = {"session_id": "22222222-3333-4444-8555-666666666666"} if has_identifier else {"status": "completed"}
    entries = [
        {"type": "user", "message": {"role": "user", "content": "依頼"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "mcp__plugin_agent-toolkit_agents_server__start",
                        "id": "start",
                        "input": {"mode": "delegate", "prompt": "作業を行う"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "toolUseResult": result,
            "mcpMeta": {"structuredContent": result},
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "start",
                        "content": json.dumps(result),
                    }
                ]
            },
        },
    ]
    if not has_identifier:
        entries = [
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "依頼"}]},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "mcp__agents_server__start",
                    "call_id": "start",
                    "arguments": {"engine": "codex"},
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "custom_tool_call_output", "call_id": "start", "output": {"status": "done"}},
            },
        ]
    transcript = tmp_path / "unresolved.jsonl"
    transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
    work = _work_dir(tmp_path)
    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(work)], now=_FIXED_NOW) == 0
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1
    record = json.loads(output)
    kind = "unresolved-record" if has_identifier else "unresolved-delegation"
    assert len(record["unconfirmed_scope"]) == 1
    event = record["unconfirmed_scope"][0]
    assert event["kind"] == kind and event["line"] == 3 and event["record"]
    assert event["next_action"] and "記録保持者" in event["next_action"]
    saved = (work / "bundle" / "unconfirmed.jsonl").read_text(encoding="utf-8")
    assert [json.loads(line) for line in saved.splitlines()] == [event]
    serialized = json.dumps(event, ensure_ascii=False)
    assert len(serialized.encode("utf-8")) > 200
    for key in ("candidates_path", "stats_path"):
        document = pathlib.Path(record[key]).read_text(encoding="utf-8")
        assert "全件はbundle/unconfirmed.jsonlへ保持する" in document
        prefix = f"- {kind}: "
        preview = next(line.removeprefix(prefix) for line in document.splitlines() if line.startswith(prefix))
        assert '"record": ' in preview
        assert preview.endswith("…") and serialized.startswith(preview[:-1])
        assert len(preview.encode("utf-8")) <= 200
    assert record["candidate_total"] == 0 and not record["mandatory_candidates"]


def _git_repository(path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(path, files={"tracked.txt": "tracked\n"}, commit_message="initial")


@pytest.mark.parametrize("linked_worktree", [False, True])
def test_prepare_resolves_reference_document_from_main_worktree_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    *,
    linked_worktree: bool,
) -> None:
    main_worktree = _git_repository(tmp_path / "dotfiles")
    target_repo = main_worktree
    if linked_worktree:
        target_repo = tmp_path / "process-loop"
        subprocess.run(
            ["git", "-C", str(main_worktree), "worktree", "add", "--detach", str(target_repo)],
            check=True,
            capture_output=True,
        )
    home = tmp_path / "home"
    document = home / ".claude" / "docs" / "session-review-dotfiles.md"
    document.parent.mkdir(parents=True)
    document.write_text("# 観点\n", encoding="utf-8")
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda _cls: home))

    assert (
        prepare.main(
            [
                "--transcript",
                str(_write_claude_transcript(tmp_path)),
                "--work-dir",
                str(_work_dir(tmp_path)),
                "--target-repo",
                str(target_repo),
            ],
            now=_FIXED_NOW,
        )
        == 0
    )

    record = json.loads(capsys.readouterr().out)
    assert record["reference_document"] == str(document)


def test_prepare_reports_missing_items(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = _write_claude_transcript(tmp_path)
    work_dir = _work_dir(tmp_path)

    assert prepare.main(["--transcript", str(tmp_path / "missing.jsonl"), "--work-dir", str(work_dir)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[0] == "不足: transcript_path"
    assert "`--transcript`" in captured.err.splitlines()[1].removeprefix("次の操作: ")

    assert prepare.main(["--agy-session-id", "absent-conversation", "--work-dir", str(work_dir)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "`--agy-session-id`" in captured.err and "`--agents-session-id`" in captured.err

    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(tmp_path / "absent")]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[0] == "不足: work_dir"
    assert "`--work-dir`" in captured.err.splitlines()[-1].removeprefix("次の操作: ")

    monkeypatch.setattr(prepare, "__file__", str(tmp_path / "detached" / "session_review_prepare.py"))
    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(work_dir)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[0] == "不足: evidence_script"


def test_default_review_uses_completed_scope_and_full_ignores_it(tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    initial = support.timestamped_entry("2026-09-06T12:00:00Z", "初回だけの発話")
    appended = support.timestamped_entry("2026-09-06T12:01:00Z", "追記した発話")
    support.write_jsonl(transcript, [initial])

    def run(name: str, *options: str) -> tuple[str, str]:
        work_dir = tmp_path / name
        work_dir.mkdir()
        assert prepare.main(["--transcript", str(transcript), "--work-dir", str(work_dir), *options], now=_FIXED_NOW) == 0
        return capsys.readouterr().out, (work_dir / "conversation.md").read_text(encoding="utf-8")

    initial_result, first = run("first")
    assert "初回だけの発話" in first
    prepared = tmp_path / "prepared.json"
    prepared.write_text(initial_result, encoding="utf-8")

    prepared_scope = pathlib.Path(json.loads(initial_result)["scope_path"])
    reviewed = session_review.directory() / "reviewed"
    reviewed.mkdir(exist_ok=True, parents=True)
    expired = reviewed / "expired.json"
    expired.write_bytes(prepared_scope.read_bytes())
    os.utime(expired, (1_700_000_000, 1_700_000_000))
    orphan_scope = session_review.read(prepared_scope)
    for entry in orphan_scope["records"].values():
        entry["path"] = str(tmp_path / "missing.jsonl")
    orphan = reviewed / "orphan.json"
    session_review.write(orphan, orphan_scope)
    referenced = reviewed / "referenced.json"
    referenced.write_bytes(expired.read_bytes())
    os.utime(referenced, (1_700_000_000, 1_700_000_000))
    session_review.write(
        session_review.directory() / "runs" / "prior.json",
        {"status": "completed", "targets": [{"key": referenced.stem}]},
    )
    assert session_review_state.main(["complete", "--prepared", str(prepared)]) == 0
    assert not orphan.exists()
    assert not expired.exists()
    assert referenced.exists()
    capsys.readouterr()

    support.write_jsonl(transcript, [initial, appended])
    _, incremental = run("incremental")
    assert "追記した発話" in incremental
    assert "初回だけの発話" not in incremental
    _, full = run("full", "--full")
    assert "初回だけの発話" in full
    assert "追記した発話" in full

    broken = session_review.directory() / "runs" / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert session_review_state.main(["complete", "--prepared", str(prepared)]) == 0
    result = capsys.readouterr()
    assert json.loads(result.out)["session_id"] == transcript.stem
    assert str(broken) in result.err
    assert "session-review-state -- complete --prepared" in result.err
    broken.unlink()
    invalid_scope = reviewed / "broken.json"
    for invalid in ("{", '{"version": 1, "records": []}', '{"version": 1, "records": null}'):
        invalid_scope.write_text(invalid, encoding="utf-8")
        assert session_review_state.main(["complete", "--prepared", str(prepared)]) == 0
        result = capsys.readouterr()
        assert json.loads(result.out)["session_id"] == transcript.stem
        assert str(invalid_scope) in result.err
