from __future__ import annotations

import json
import pathlib
import shlex
from typing import Any

import pytest
import session_review_evidence as evidence
import session_review_prepare as prepare
from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.serve import sessions_models
from agent_toolkit._common import message_format
from agent_toolkit._testing import delegated_threads
from agent_toolkit._testing import session_evidence_support as support
from agent_toolkit._testing.session_review_prepare_support import (
    _FIXED_NOW,
    _LONG_INTERVENTION,
    _bundle_rows,
    _work_dir,
    _write_claude_transcript,
)
from agent_toolkit._testing.session_review_prepare_support import _isolate_failure_ledger as _isolate_failure_ledger


@pytest.mark.parametrize("delivery", ["text", "send", "codex"])
def test_delegate_improvements_reach_prepare(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], delivery: str
) -> None:
    threads = delegated_threads.write_delegated_threads(tmp_path)
    monkeypatch.setenv("HOME", str(threads.home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(threads.home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(threads.codex_home))
    improvement = "気付いた改善点: 正常な委譲返却に含まれる新しい機会"
    body = "説明。" * 1000 + "\n" + improvement + "\n" + "補足。" * 1000
    delegated_threads.append_return(threads, body, delivery)
    work = _work_dir(tmp_path)
    assert prepare.main(["--transcript", str(threads.transcript), "--work-dir", str(work)], now=_FIXED_NOW) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["improvement_lines"] == [improvement]
    assert improvement in pathlib.Path(record["candidates_path"]).read_text(encoding="utf-8")


def test_prepare_preserves_main_utterances_over_budget(tmp_path, capsys):
    transcript = tmp_path / "77777777-1111-4222-8333-444444444444.jsonl"
    user = "前の行\n  空白を含むユーザー発話。" * 2200
    reply = "後の行\n  空白を含むメイン発話。" * 2200
    entries = [
        support.timestamped_entry("2026-10-19T00:00:00Z", user),
        {
            "type": "assistant",
            "timestamp": "2026-10-19T00:00:01Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]},
        },
    ]
    support.write_jsonl(transcript, entries)
    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(_work_dir(tmp_path))], now=_FIXED_NOW) == 0
    record = json.loads(capsys.readouterr().out)
    conversation = pathlib.Path(record["conversation_path"]).read_text(encoding="utf-8")
    full_path = pathlib.Path(record["conversation_utterances_path"])
    full = full_path.read_text(encoding="utf-8")
    assert f"]({full_path.name})" in conversation
    assert full.index(user) < full.index(reply)
    assert len(conversation.encode("utf-8")) <= 100_000 < len(full.encode("utf-8"))
    assert record["conversation_over_budget_bytes"] == 0
    assert record["conversation_inline_over_budget_bytes"] > 0
    assert user not in conversation and reply not in conversation

    support.write_jsonl(transcript, [support.timestamped_entry("2026-10-19T00:00:00Z", "短い発話")])
    assert (
        prepare.main(["--transcript", str(transcript), "--work-dir", record["work_dir"], "--conversation-only"], now=_FIXED_NOW)
        == 0
    )
    next_record = json.loads(capsys.readouterr().out)
    assert next_record["conversation_utterances_path"] is None
    assert next_record["conversation_inline_over_budget_bytes"] == 0
    assert not full_path.exists()


def test_prepare_writes_conversation_candidates_and_stats_without_queue_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "no-atk"))
    work_dir = _work_dir(tmp_path)
    transcript = _write_claude_transcript(tmp_path)

    exit_code = prepare.main(["--transcript", str(transcript), "--work-dir", str(work_dir)], now=_FIXED_NOW)

    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert len(stdout.splitlines()) == 1
    record = json.loads(stdout)
    assert record["candidate_counts"] == {"hook-notice": 1, "user-intervention": 1}
    assert record["candidate_total"] == 2
    assert record["excluded_counts"]["single-session-failure"] == 1
    assert record["failure_ledger_skipped"] == 0
    assert record["utterance_counts"] == {"user": 2, "assistant": 1}
    assert record["elapsed_seconds"] == 60
    assert record["prepared_at"] == _FIXED_NOW.astimezone().isoformat(timespec="seconds")
    assert record["reference_document"] is None
    for key in ("conversation_path", "candidates_path", "stats_path"):
        assert pathlib.Path(record[key]).parent == work_dir
        assert pathlib.Path(record[key]).is_file()

    conversation = pathlib.Path(record["conversation_path"]).read_text(encoding="utf-8")
    assert "初期要求" in conversation
    assert "I will run the linter now." in conversation
    assert "agent-toolkit-auto-inserted" not in conversation
    calls = [line for line in conversation.splitlines() if line.startswith("- 呼出 ")]
    assert len(calls) == 1
    assert calls[0].startswith(f"- 呼出 Bash claude:{transcript.stem}:2（失敗1件）:")
    assert '"command": "make lint"' in calls[0]
    assert "Error: 検査に失敗した" not in conversation
    assert len(conversation.encode("utf-8")) <= 100_000
    assert "hook_additional_context" not in conversation
    assert _LONG_INTERVENTION in conversation
    assert f"claude:{transcript.stem}:5" in conversation
    quoted = shlex.quote(str(transcript.resolve()))
    assert f"atk run-script session-review-evidence -- {quoted} --detail <記録位置>" in conversation

    candidates = pathlib.Path(record["candidates_path"]).read_text(encoding="utf-8")
    assert "- 候補: 2件（hook-notice 1件、user-intervention 1件）" in candidates
    assert "r1:3" in candidates and "claude:11111111-2222-3333-4444-555555555555=メイン" in candidates
    assert "単発の失敗1件" in candidates
    index = _bundle_rows(record, "review-index.jsonl")
    assert len(index) == 3 and sum(item["mandatory"] for item in index) == 1
    details = [json.loads((work_dir / "bundle" / item["evidence_path"]).read_text(encoding="utf-8")) for item in index]
    assert any("make lint" in json.dumps(item, ensure_ascii=False) for item in details)

    assert _LONG_INTERVENTION not in candidates
    assert any(_LONG_INTERVENTION in json.dumps(item, ensure_ascii=False) for item in details)
    assert "直前と直後のユーザー発話" not in candidates

    stats = pathlib.Path(record["stats_path"]).read_text(encoding="utf-8")
    assert "- 経過秒: 60秒（セッションの最初の記録から準備時点まで）" in stats
    assert pathlib.Path(record["comparison_materials_path"]).is_file()


def test_prepare_lists_offered_answer_as_mandatory_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "no-atk"))
    work_dir = _work_dir(tmp_path)
    entries = [
        {"type": "user", "timestamp": "2026-09-06T12:00:00Z", "message": {"role": "user", "content": "初期要求"}},
        {
            "type": "assistant",
            "timestamp": "2026-09-06T12:00:10Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "AskUserQuestion",
                        "id": "toolu_question",
                        "input": {
                            "questions": [
                                {"question": "方針", "options": [{"label": "既存機構へ統合"}, {"label": "新機構を追加"}]}
                            ]
                        },
                    }
                ],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-09-06T12:00:20Z",
            "toolUseResult": {"answers": {"方針": "既存機構へ統合"}, "annotations": {}},
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_question", "content": "回答"}],
            },
        },
    ]
    transcript = tmp_path / "11111111-2222-3333-4444-555555555555.jsonl"
    transcript.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")

    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(work_dir)], now=_FIXED_NOW) == 0

    record = json.loads(capsys.readouterr().out)
    assert "user-intervention" not in record["candidate_counts"]
    assert record["candidate_counts"]["confirmation-request"] == 1
    assert "question-answer" not in record["excluded_counts"]
    assert record["mandatory_candidates"] == ["c0001"]
    candidates = pathlib.Path(record["candidates_path"]).read_text(encoding="utf-8")
    assert "- c0001 confirmation-request（発生1件、評価が必須）: 方針" in candidates
    assert "評価が必須: 1件" in candidates
    candidate = next(item for item in _bundle_rows(record, "candidates.jsonl") if item.get("kind") == "candidate")
    assert [option["label"] for option in candidate["assistant_context"][0]["options"]] == ["既存機構へ統合", "新機構を追加"]
    assert candidate["user_response"] == [{"answers": ["既存機構へ統合"]}]
    assert _bundle_rows(record, "review-index.jsonl")[0]["mandatory"] is True


def test_prepare_reads_codex_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    codex_home = tmp_path / "codex-home"
    rollout_dir = codex_home / "sessions" / "2026" / "09" / "06"
    rollout_dir.mkdir(parents=True)
    thread_id = "019900aa-bbbb-7ccc-8ddd-eeeeeeeeeeee"
    entries = [
        {
            "timestamp": "2026-09-06T12:00:00Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "依頼"}]},
        },
        {
            "timestamp": "2026-09-06T12:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "call-ls",
                "arguments": json.dumps({"cmd": "ls docs"}),
            },
        },
        {
            "timestamp": "2026-09-06T12:00:02Z",
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": "call-ls", "output": "成功した出力の本文"},
        },
        {
            "timestamp": "2026-09-06T12:00:03Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "call_id": "call-patch",
                "input": "*** Begin Patch\n*** Update File: docs/a.md\n+書き込む本文\n*** End Patch",
            },
        },
        {
            "timestamp": "2026-09-06T12:00:04Z",
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {
                    "type": "CommandExecution",
                    "status": "failed",
                    "command": ["rg", "x"],
                    "exit_code": 2,
                    "stderr": "rg: 失敗",
                },
            },
        },
    ]
    (rollout_dir / f"rollout-test-{thread_id}.jsonl").write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    exit_code = prepare.main(["--codex-thread-id", thread_id, "--work-dir", str(_work_dir(tmp_path))], now=_FIXED_NOW)

    assert exit_code == 0, capsys.readouterr().err
    record = json.loads(capsys.readouterr().out)
    assert record["candidate_total"] == 0
    assert record["utterance_counts"] == {"user": 1, "assistant": 0}
    conversation = pathlib.Path(record["conversation_path"]).read_text(encoding="utf-8")
    assert f"--codex-thread-id {thread_id} --detail <記録位置>" in conversation
    calls = [line for line in conversation.splitlines() if line.startswith("- 呼出 ")]
    assert len(calls) == 3
    for row, tool, line, body in zip(
        calls,
        ("exec_command", "apply_patch", "CommandExecution"),
        (2, 4, 5),
        ("ls docs", "docs/a.md", "rg x"),
        strict=True,
    ):
        assert row.startswith(f"- 呼出 {tool} ") and f":{line}" in row and body in row
    assert "rg: 失敗" not in conversation and "成功した出力の本文" not in conversation
    assert "失敗1件" in conversation
    assert "候補として残す問題は無かった。" in pathlib.Path(record["candidates_path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("existing_ledger", [False, True])
def test_prepare_conversation_only_preserves_failure_ledger(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    *,
    existing_ledger: bool,
) -> None:
    transcript = _write_claude_transcript(tmp_path)
    work = _work_dir(tmp_path)
    ledger = tmp_path / "state" / "session-review" / "failure-signatures.jsonl"
    original = "既存の失敗署名の記録\n"
    if existing_ledger:
        ledger.parent.mkdir(parents=True)
        ledger.write_text(original, encoding="utf-8")

    assert (
        prepare.main(
            [
                "--transcript",
                str(transcript),
                "--work-dir",
                str(work),
                "--conversation-only",
            ],
            now=_FIXED_NOW,
        )
        == 0
    )

    record = json.loads(capsys.readouterr().out)
    conversation = pathlib.Path(record["conversation_path"]).read_text(encoding="utf-8")
    assert "初期要求" in conversation
    calls = [line for line in conversation.splitlines() if line.startswith("- 呼出 ")]
    assert len(calls) == 1 and "make lint" in calls[0]
    assert f"claude:{transcript.stem}:2（失敗1件）:" in calls[0]
    assert record["conversation_utf8_bytes"] == len(conversation.encode("utf-8"))
    assert record["conversation_limit_bytes"] == 100_000
    assert not (work / "candidates.md").exists()
    assert not (work / "stats.md").exists()
    assert not (work / "comparison-materials.md").exists()
    assert not (work / "bundle" / "conversation-source.json").exists()
    assert not (work / "bundle" / "unconfirmed.jsonl").exists()
    assert not (work / "bundle" / "recovered.jsonl").exists()
    assert ledger.exists() is existing_ledger
    if existing_ledger:
        assert ledger.read_text(encoding="utf-8") == original


def _file_body(name: str) -> str:
    return "\n".join(f"{name}-line-{index}" for index in range(20))


@pytest.mark.parametrize(
    ("mode", "limit", "expected"),
    [("--conversation-window", None, 16000), ("--conversation-digest", None, 30000), ("--conversation-digest", 16000, 16000)],
)
def test_conversation_limit(tmp_path, capsys, mode, limit, expected):
    args = [
        "--transcript",
        str(_write_claude_transcript(tmp_path)),
        "--work-dir",
        str(_work_dir(tmp_path)),
        "--conversation-only",
    ]
    if limit is not None:
        args.extend(["--conversation-max-bytes", str(limit)])
        assert prepare.main(args, now=_FIXED_NOW) == 2
        assert "--conversation-window" in capsys.readouterr().err
    assert prepare.main([*args, mode], now=_FIXED_NOW) == 0
    assert json.loads(capsys.readouterr().out)["conversation_limit_bytes"] == expected


def test_long_conversation_digest_is_saved_in_one_run(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    entries = [
        support.timestamped_entry("2026-10-19T00:00:00Z", f"{index}番目の依頼。" + "経緯の説明。" * 200) for index in range(80)
    ]
    transcript = tmp_path / "77777777-1111-4222-8333-444444444444.jsonl"
    support.write_jsonl(transcript, entries)

    def digest(name: str, *limit: str) -> int:
        work = tmp_path / name
        work.mkdir()
        return prepare.main(
            ["--transcript", str(transcript), "--work-dir", str(work), "--conversation-only", "--conversation-digest", *limit],
            now=_FIXED_NOW,
        )

    assert digest("omitted") == 0
    record = json.loads(capsys.readouterr().out)
    size = record["conversation_utf8_bytes"]
    assert record["conversation_over_budget_bytes"] == size - 30000 > 0
    assert digest("limited", "--conversation-max-bytes", "30000") == 2
    assert f"--conversation-max-bytes {size}を指定して再実行する" in capsys.readouterr().err
    assert digest("retried", "--conversation-max-bytes", str(size)) == 0
    retried = json.loads(capsys.readouterr().out)
    documents = [pathlib.Path(item["conversation_path"]).read_text(encoding="utf-8") for item in (record, retried)]
    assert documents[0].replace(record["work_dir"], "") == documents[1].replace(retried["work_dir"], "")


def test_digest_distinguishes_delivered_replies_from_attempts_and_clarification(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stamp = "2026-10-19T00:00:00Z"
    send = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
    cases = [
        ("送信成功", send, "回答: 設定の根拠はここにある。", False, "返答の記録あり"),
        ("送信失敗", send, "送れなかった根拠の説明。", True, "返答の記録なし・送信失敗"),
        ("送達不明", send, "結果を記録していない送信。", None, "返答は未確認"),
        ("聞き返し", "AskUserQuestion", "どちらの設定か。", False, "確認中"),
        ("正式回答待ち", send, "発話の理解: 調査後に正式回答を送る。", False, "一次回答のみ"),
        ("次回に正式回答", send, "発話の理解: 正式回答は次の返信でお届けします。", False, "一次回答のみ"),
        ("送達した一次回答", send, "一次回答: 設定はAです。", False, "一次回答のみ"),
        ("次回に送る約束なし", send, "発話の理解: 正式回答は次の返信では送りません。", False, "返答は未確認"),
        ("進捗だけ", send, "進捗: 設定を読み取っている。", False, "返答は未確認"),
        ("送達した待機のみ", send, "結果を待ちます。", False, "返答の記録なし"),
        ("送達した返答を併記", send, "結果を待ちます。\nただし現在の設定はAです。", False, "返答の記録あり"),
    ]
    entries: list[dict[str, Any]] = []
    expected = {}
    for index, (question, tool, text, failed, marker) in enumerate(cases):
        call_id = f"tool-{index}"
        entries.append(support.timestamped_entry(stamp, question))
        inputs = {"message": text} if tool == send else {"questions": [{"question": text}]}
        entries.append(support.claude_call(stamp, call_id, tool, inputs))
        if failed is not None:
            result = support.claude_result(stamp, call_id, "" if failed else "成功")
            result["message"]["content"][0]["is_error"] = failed
            entries.append(result)
        expected[question] = marker
    for question, text, marker in (
        ("通常発話の待機のみ", "待機中: abc123", "返答の記録なし"),
        ("組み込み委譲を待機", "待機中: /root/estimate", "返答の記録なし"),
        ("組み込み委譲の待機と返答", "待機中: /root/estimate\n現在の設定はBです。", "返答の記録あり"),
        ("通常発話で一次回答", "一次回答: 設定はAです。", "一次回答のみ"),
        ("通常発話で次の回答を明示", "発話の理解: 正式回答は次の返信でお届けします。", "一次回答のみ"),
        ("通常発話で確認作業だけ", "進捗: 設定を調べています。", "返答は未確認"),
        ("通常発話で正式回答", "正式回答: 設定はBです。", "返答の記録あり"),
        ("通常発話で返答を併記", "作業を続けます。\n現在の設定はBです。", "返答の記録あり"),
    ):
        entries.append(support.timestamped_entry(stamp, question))
        entries.append(
            {
                "type": "assistant",
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"},
            }
        )
        expected[question] = marker
    path = tmp_path / "77777777-1111-4222-8333-444444444445.jsonl"
    support.write_jsonl(path, entries)
    assert (
        prepare.main(
            ["--transcript", str(path), "--work-dir", str(_work_dir(tmp_path)), "--conversation-only", "--conversation-digest"],
            now=_FIXED_NOW,
        )
        == 0
    )
    document = pathlib.Path(json.loads(capsys.readouterr().out)["conversation_path"]).read_text(encoding="utf-8")
    assert [line for line in document.splitlines() if line.startswith("- ユーザー:")] == [
        f"- ユーザー: 【{marker}】{question}" for question, marker in expected.items()
    ]


def test_prepare_omits_tool_result_bodies_in_claude_conversation(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    persisted = "<persisted-output>\nOutput too large (73.7KB). Full output saved to: /tmp/saved.txt\n" + _file_body("saved")
    calls: list[tuple[str, str, dict[str, Any], str, bool]] = [
        ("read", "Read", {"file_path": "/repo/read.md", "offset": 3}, _file_body("read"), False),
        ("pipe", "Bash", {"command": "rg -n needle /repo | head -20"}, _file_body("pipe"), False),
        ("failed", "Bash", {"command": "make lint"}, _file_body("failed"), True),
        ("persisted", "Read", {"file_path": "/repo/persisted.md"}, persisted, False),
    ]
    entries: list[dict[str, Any]] = [support.timestamped_entry("2026-10-19T00:00:00Z", "依頼")]
    for index, (call_id, name, tool_input, content, is_error) in enumerate(calls, start=1):
        entries.append(support.claude_call(f"2026-10-19T00:0{index}:00Z", call_id, name, tool_input))
        result = support.claude_result(f"2026-10-19T00:0{index}:30Z", call_id, content)
        result["message"]["content"][0]["is_error"] = is_error
        entries.append(result)
    transcript = tmp_path / "77777777-1111-4222-8333-444444444444.jsonl"
    support.write_jsonl(transcript, entries)

    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(_work_dir(tmp_path))], now=_FIXED_NOW) == 0

    conversation = pathlib.Path(json.loads(capsys.readouterr().out)["conversation_path"]).read_text(encoding="utf-8")
    assert "依頼" in conversation
    call_rows = [line for line in conversation.splitlines() if line.startswith("- 呼出 ")]
    assert len(call_rows) == 4
    records, broken = session_record_format.parse_records(transcript.read_text(encoding="utf-8"), include_positions=True)
    detail = sessions_models.build_detail("claude", records, broken_lines=broken, subagents=None, subagents_unavailable=False)
    labels = [row["label"].replace("record:", f"claude:{transcript.stem}:") for row in detail["conversation"]]
    document_rows = [row for row in conversation.splitlines() if row.startswith(("- ユーザー ", "- 呼出 "))]
    assert len(labels) == len(document_rows)
    assert all(row.startswith(label) for label, row in zip(labels, document_rows, strict=True))

    for row, (_, tool, tool_input, _, _), line in zip(call_rows, calls, (2, 4, 6, 8), strict=True):
        assert row.startswith(f"- 呼出 {tool} claude:{transcript.stem}:{line}")
        assert json.dumps(tool_input, ensure_ascii=False) in row
    assert "失敗1件" in conversation
    for name in ("read", "pipe", "failed", "saved"):
        assert f"{name}-line-" not in conversation
    assert "Output too large" not in conversation
    locator = f"claude:{transcript.stem}:3"
    assert f"claude:{transcript.stem}:2:" in conversation
    assert len(conversation.encode("utf-8")) <= 100_000
    assert evidence.main([str(transcript), "--detail", locator]) == 0
    assert "read-line-19" in capsys.readouterr().out


def test_prepare_summarizes_codex_tool_activity(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    thread_id = "019a0000-1111-7222-8333-444444444444"
    rollout_dir = tmp_path / "codex-home" / "sessions" / "2026" / "10" / "19"

    def command_execution(line_time: str, item_id: str, command: str, output: str, exit_code: int) -> dict[str, Any]:
        item = {
            "type": "CommandExecution",
            "id": item_id,
            "command": ["/bin/bash", "-lc", command],
            "cwd": "file:///repo",
            "status": "completed" if exit_code == 0 else "failed",
            "aggregated_output": output,
            "exit_code": exit_code,
        }
        return {"timestamp": line_time, "type": "event_msg", "payload": {"type": "item_completed", "item": item}}

    def exec_command(line_time: str, call_id: str, command: str, output: str, exit_code: int) -> list[dict[str, Any]]:
        header = f"Chunk ID: abc\nWall time: 0.0 seconds\nProcess exited with code {exit_code}\nOutput:\n"
        return [
            support.codex_item(
                line_time,
                {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": call_id,
                    "arguments": json.dumps({"cmd": command}),
                },
            ),
            support.codex_item(line_time, {"type": "function_call_output", "call_id": call_id, "output": header + output}),
        ]

    transcript = rollout_dir / f"rollout-2026-10-19T00-00-00-{thread_id}.jsonl"
    support.write_jsonl(
        transcript,
        [
            support.codex_item(
                "2026-10-19T00:00:00Z",
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "依頼"}]},
            ),
            command_execution("2026-10-19T00:00:01Z", "exec-sed", "sed -n '1,40p' /repo/sed.md", _file_body("sed"), 0),
            command_execution("2026-10-19T00:00:02Z", "exec-failed", "make check", _file_body("checked"), 1),
            *exec_command("2026-10-19T00:00:03Z", "call-ok", "rg -n needle /repo", _file_body("found"), 0),
            *exec_command("2026-10-19T00:00:04Z", "call-ng", "make lint", _file_body("linted"), 2),
        ],
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))

    assert prepare.main(["--codex-thread-id", thread_id, "--work-dir", str(_work_dir(tmp_path))], now=_FIXED_NOW) == 0

    conversation = pathlib.Path(json.loads(capsys.readouterr().out)["conversation_path"]).read_text(encoding="utf-8")
    calls = [line for line in conversation.splitlines() if line.startswith("- 呼出 ")]
    assert len(calls) == 4
    for row, tool, line, command in zip(
        calls,
        ("CommandExecution", "CommandExecution", "exec_command", "exec_command"),
        (2, 3, 4, 6),
        ("/repo/sed.md", "make check", "rg -n needle /repo", "make lint"),
        strict=True,
    ):
        assert row.startswith(f"- 呼出 {tool} ") and f":{line}" in row and command in row
    assert "失敗1件" in calls[1] and "失敗1件" in calls[3]
    assert "失敗" not in calls[0] and "失敗" not in calls[2]
    assert len(conversation.encode("utf-8")) <= 100_000
    for name in ("sed", "checked", "found", "linted"):
        assert f"{name}-line-" not in conversation
    assert "Chunk ID: abc" not in conversation

    records, broken = session_record_format.parse_records(transcript.read_text(encoding="utf-8"), include_positions=True)
    detail = sessions_models.build_detail("codex", records, broken_lines=broken, subagents=None, subagents_unavailable=False)
    labels = [
        row["label"].replace("record:", f"codex:{transcript.stem.removeprefix('rollout-')}:") for row in detail["conversation"]
    ]
    document_rows = [row for row in conversation.splitlines() if row.startswith(("- ユーザー ", "- 呼出 "))]
    assert len(labels) == len(document_rows)
    assert all(row.startswith(label) for label, row in zip(labels, document_rows, strict=True))


def test_prepare_keeps_reference_to_fork_context(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex"))
    child = tmp_path / "rollout-child.jsonl"
    rows = [
        {"type": "session_meta", "payload": {"id": "child", "forked_from_id": "parent"}},
        {
            "type": "response_item",
            "payload": {"type": "function_call", "name": "exec", "call_id": "inherited", "arguments": "{}"},
        },
    ]
    child.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    work = _work_dir(tmp_path)
    assert prepare.main(["--transcript", str(child), "--work-dir", str(work)], now=_FIXED_NOW) == 0
    result = json.loads(capsys.readouterr().out)
    conversation = pathlib.Path(result["conversation_path"]).read_text(encoding="utf-8")
    assert "`codex:child:2〜2`" in conversation
    assert "帰属不明のため操作数から除外" in conversation
    assert "`codex:parent`" in conversation


def _assistant_text(stamp: str, text: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "timestamp": stamp,
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"},
    }


def _digest(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], transcript: pathlib.Path) -> str:
    assert (
        prepare.main(
            [
                "--transcript",
                str(transcript),
                "--work-dir",
                str(_work_dir(tmp_path)),
                "--conversation-only",
                "--conversation-digest",
            ],
            now=_FIXED_NOW,
        )
        == 0
    )
    return pathlib.Path(json.loads(capsys.readouterr().out)["conversation_path"]).read_text(encoding="utf-8")


def test_digest_after_compaction_shows_arrived_results_and_later_operations(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stamp = "2026-12-01T05:52:00Z"
    wait_summary = (
        "終了: 1件\n"
        "終了行: session_id=11111111-aaaa label=lane-02-exec-review status=completed agent_message_path=/tmp/r.md\n"
        "本文開始: session_id=11111111-aaaa\n状態: completed\n未解決の指摘数: 0\n本文終了: session_id=11111111-aaaa\n"
    )
    mcp_wait = json.dumps(
        [{"session_id": "22222222-bbbb", "label": "write-awi", "status": "failed", "agent_message": "原稿を保存できない"}]
    )
    entries: list[dict[str, Any]] = [
        support.timestamped_entry(stamp, "原稿を検収してから保存して"),
        _assistant_text(stamp, "検収担当へ2回目の判定を頼んだ"),
        support.claude_call(stamp, "call-wait", "Bash", {"command": "atk agents wait"}),
        support.claude_result(stamp, "call-wait", wait_summary),
        support.claude_call(stamp, "call-mcp", "mcp__plugin_agent-toolkit_agents_server__wait", {}),
        support.claude_result(stamp, "call-mcp", mcp_wait),
        support.timestamped_entry(
            stamp,
            "<task-notification>\n<task-id>bq1</task-id>\n<output-file>/tmp/bq1.output</output-file>\n"
            '<status>completed</status>\n<summary>Background command "make test" completed (exit code 0)</summary>\n'
            "</task-notification>",
        ),
        support.timestamped_entry(stamp, '<cross-session-message from="peer-1">統合を始めてよい</cross-session-message>'),
        support.timestamped_entry(
            stamp,
            'Another Claude session sent a message:\n<agent-message from="a9f0">\n[Subagent hand-back] The text below is '
            "the final report of a subagent. The report follows:\n  状態: completed\n  結果: 指摘3件。原稿の2節を直す\n"
            "</agent-message>",
        ),
        support.claude_call(stamp, "call-edit", "Edit", {"file_path": "/repo/draft.md", "old_string": "a", "new_string": "b"}),
        support.claude_result(stamp, "call-edit", "updated"),
        {"type": "system", "subtype": "compact_boundary", "timestamp": stamp, "content": "Conversation compacted"},
    ]
    transcript = tmp_path / "77777777-1111-4222-8333-444444444446.jsonl"
    support.write_jsonl(transcript, entries)

    document = _digest(tmp_path, capsys, transcript)

    rows = [line for line in document.splitlines() if line.startswith("- ")]
    record = f"claude:{transcript.stem}"
    assert rows[1] == "- エージェント: 検収担当へ2回目の判定を頼んだ"
    assert rows[2] == (
        f"- 到着（agents wait）: 11111111-aaaa(lane-02-exec-review) completed 記録位置 {record}:4: "
        "状態: completed 未解決の指摘数: 0"
    )
    assert rows[3] == f"- 到着（agents wait）: 22222222-bbbb(write-awi) failed 記録位置 {record}:6: 原稿を保存できない"
    assert rows[4].startswith(f"- 到着（task-notification）: bq1 completed 記録位置 {record}:7: Background command")
    assert rows[4].endswith("出力: /tmp/bq1.output")
    assert rows[5] == f"- 到着（cross-session-message）: peer-1 連絡 記録位置 {record}:8: 統合を始めてよい"
    assert rows[6] == f"- 到着（agent hand-back）: a9f0 状態: completed 記録位置 {record}:9: 結果: 指摘3件。原稿の2節を直す"
    assert document.endswith(
        "## 最後のエージェント発話より後の操作\n\n"
        "- Bash atk agents wait\n- mcp__plugin_agent-toolkit_agents_server__wait\n- Edit /repo/draft.md\n"
    )


def test_digest_shows_codex_subagent_notification(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    entries = [
        support.codex_item(
            "2026-09-06T12:00:00Z", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "依頼"}]}
        ),
        support.codex_item(
            "2026-09-06T12:00:01Z",
            {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": '<subagent_notification>\n{"agent_path":"01a0280f","status":{"completed":"状態: completed"}}',
                    }
                ],
            },
        ),
    ]
    transcript = tmp_path / "rollout-2026-09-06T12-00-00-019900aa-bbbb-7ccc-8ddd-eeeeeeeeeee1.jsonl"
    support.write_jsonl(transcript, entries)

    document = _digest(tmp_path, capsys, transcript)

    assert "- 到着（subagent_notification）: 01a0280f completed 記録位置 " in document
    assert document.rstrip().endswith(": 状態: completed")


def test_digest_shows_failed_background_task_and_foreground_agent_result(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stamp = "2026-12-01T05:52:00Z"
    agent_result = support.claude_result(stamp, "call-agent", "検収の結果: 指摘なし")
    agent_result["toolUseResult"] = {"status": "completed", "agentId": "a77", "summary": "検収の結果: 指摘なし"}
    entries: list[dict[str, Any]] = [
        support.timestamped_entry(stamp, "検収して"),
        _assistant_text(stamp, "検収担当を起動した"),
        support.claude_call(stamp, "call-agent", "Agent", {"description": "検収", "prompt": "原稿を検収する"}),
        agent_result,
        support.timestamped_entry(
            stamp,
            "<task-notification>\n<task-id>bq2</task-id>\n<status>failed</status>\n"
            '<summary>Background command "make test" failed (exit code 2)</summary>\n</task-notification>',
        ),
    ]
    transcript = tmp_path / "77777777-1111-4222-8333-444444444447.jsonl"
    support.write_jsonl(transcript, entries)

    document = _digest(tmp_path, capsys, transcript)

    record = f"claude:{transcript.stem}"
    rows = [line for line in document.splitlines() if line.startswith("- 到着")]
    assert rows == [
        f"- 到着（Agent）: a77 completed 記録位置 {record}:4: 検収の結果: 指摘なし",
        f'- 到着（task-notification）: bq2 failed 記録位置 {record}:5: Background command "make test" failed (exit code 2)',
    ]


def test_delivery_strips_only_known_leading_notices() -> None:
    resources = message_format.auto_message("案内", source="agent-toolkit", kind="plugin-resources")
    caller = message_format.auto_message("バージョン", source="agent-toolkit", kind="caller-runtime")
    literal = f"{caller}\n\n依頼の一部"
    delivery = message_format.auto_message(literal, source="agents-server", kind="delivery")
    resumed = message_format.auto_message("再開", source="agent-toolkit", kind=message_format.RESUMED_TURN_KIND)
    prefix = "\n\n".join([resumed, caller, resources, resources, caller])
    assert message_format.delegation_delivery_body(f"{prefix}\n\n{delivery}") == literal
    other = message_format.auto_message("別の案内", source="other", kind="caller-runtime")
    assert message_format.delegation_delivery_body(f"{prefix}\n\n{other}\n\n{delivery}") is None
    assert message_format.delegation_delivery_body(f"{prefix}\n\n{delivery.removesuffix('</atk-auto>')}") is None


@pytest.mark.parametrize("host", ["claude", "claude-queued", "codex"])
@pytest.mark.parametrize("duplicate", [False, True])
def test_digest_shows_follow_up_delivery_in_full_after_the_first_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], host: str, duplicate: bool
) -> None:
    resources = message_format.auto_message("追送のリソース案内", source="agent-toolkit", kind="plugin-resources")
    if duplicate:
        caller = message_format.auto_message("委譲元のバージョン", source="agent-toolkit", kind="caller-runtime")
        resources = "\n\n".join([resources, caller, caller])
    follow_up = "追加の作業。" + "全文を保つ本文。" * 300
    texts = [
        message_format.auto_message("最初の依頼", source="agents-server", kind="delivery"),
        f"{resources}\n\n{message_format.auto_message(follow_up, source='agents-server', kind='delivery')}",
    ]
    stamp = "2026-09-06T12:00:00Z"
    if host != "codex":
        entries: list[dict[str, Any]] = [
            support.timestamped_entry(stamp, texts[0]),
            {
                "type": "assistant",
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [{"type": "text", "text": "着手する"}]},
            },
            support.timestamped_entry(stamp, texts[1])
            if host == "claude"
            else {
                "type": "attachment",
                "timestamp": stamp,
                "attachment": {
                    "type": "queued_command",
                    "prompt": texts[1],
                    "commandMode": "prompt",
                    "hostsOwnTurn": True,
                },
            },
        ]
        path = tmp_path / "77777777-1111-4222-8333-444444444446.jsonl"
        support.write_jsonl(path, entries)
        arguments = ["--transcript", str(path)]
    else:
        codex_home = tmp_path / "codex-home"
        rollout_dir = codex_home / "sessions" / "2026" / "09" / "06"
        rollout_dir.mkdir(parents=True)
        thread_id = "019900aa-bbbb-7ccc-8ddd-eeeeeeeeeeef"

        def message(role: str, kind: str, text: str) -> dict[str, Any]:
            return {
                "timestamp": stamp,
                "type": "response_item",
                "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]},
            }

        entries = [message("user", "input_text", texts[0]), message("assistant", "output_text", "着手する")]
        entries.append(message("user", "input_text", texts[1]))
        support.write_jsonl(rollout_dir / f"rollout-test-{thread_id}.jsonl", entries)
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        arguments = ["--codex-thread-id", thread_id]

    assert (
        prepare.main(
            [*arguments, "--work-dir", str(_work_dir(tmp_path)), "--conversation-only", "--conversation-digest"],
            now=_FIXED_NOW,
        )
        == 0
    )

    output = json.loads(capsys.readouterr().out)
    assert output["conversation_window"]["user_count"] == 0
    document = pathlib.Path(output["conversation_path"]).read_text(encoding="utf-8")
    rows = [line for line in document.splitlines() if line.startswith("- 委譲元の")]
    assert rows == ["- 委譲元の依頼: 最初の依頼", f"- 委譲元の追送: {follow_up}"]
    assert "追送のリソース案内" not in document
    assert "委譲元のバージョン" not in document


def test_conversation_orders_mixed_offsets_by_instant() -> None:
    from agent_toolkit._common.session_conversation_rows import ConversationRow
    from session_review_prepare_conversation import _merge_by_time

    first = ConversationRow("", "先", 0, "", "2026-12-12T20:46:12+09:00")
    second = ConversationRow("", "後", 0, "", "2026-12-12T11:47:00Z")
    assert _merge_by_time([[second], [first]]) == [first, second]


@pytest.mark.parametrize(
    ("option", "value", "required"),
    [
        ("--conversation-record", "main", ["--conversation-window"]),
        ("--conversation-since", "2026-12-01T00:00:00+09:00", ["--conversation-window"]),
        ("--conversation-until", "2026-12-01T00:00:00+09:00", ["--conversation-window"]),
        ("--conversation-recent", "1", ["--conversation-window"]),
        ("--conversation-after", "0", ["--conversation-window", "--work-dir"]),
        ("--conversation-max-bytes", "100", ["--conversation-window", "--conversation-digest"]),
        ("--conversation-digest", None, ["--conversation-window"]),
    ],
)
def test_conversation_option_help_names_what_it_depends_on(tmp_path, capsys, option, value, required):
    given = [option] if value is None else [option, value]
    conflicting = ["--conversation-window"] if value is None else []
    assert prepare.main(["--transcript", str(tmp_path / "missing.jsonl"), *given, *conflicting], now=_FIXED_NOW) != 0
    assert "--conversation-window" in "".join(capsys.readouterr())
    text = next(action.help or "" for action in prepare._build_parser()._actions if option in action.option_strings)
    assert not [name for name in required if name not in text]
