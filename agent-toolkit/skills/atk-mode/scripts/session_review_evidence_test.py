from __future__ import annotations

import json
import pathlib

import pytest
import session_evidence_extract as evidence_extract
import session_review_evidence as evidence
from agent_toolkit._agents_server import backends
from agent_toolkit._testing.helpers import _write_transcript
from agent_toolkit._testing.session_evidence_support import read_jsonl, timestamped_entry


def test_send_to_user_message_is_assistant_event(tmp_path: pathlib.Path) -> None:
    call = {"type": "tool_use", "id": "toolu_1", "name": "mcp__agent-toolkit__send_to_user", "input": {"message": "途中の報告"}}
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "依頼"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [call]}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "最終結果"}]}},
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert [(event["kind"], event["text"]) for event in events] == [
        ("user", "依頼"),
        ("assistant", "途中の報告"),
        ("final-result", "最終結果"),
    ]


@pytest.mark.parametrize("work_position", ["none", "before", "after", "next-entry"])
def test_sent_final_result_uses_work_order(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], work_position: str
) -> None:
    sent = {"type": "tool_use", "id": "sent", "name": "mcp__agent-toolkit__send_to_user", "input": {"message": "結果の報告"}}
    work = {"type": "tool_use", "id": "work", "name": "Bash", "input": {"command": "pwd"}}
    blocks = [work, sent] if work_position == "before" else [sent, work] if work_position == "after" else [sent]
    entries = [{"type": "assistant", "message": {"role": "assistant", "content": blocks}}]
    if work_position == "next-entry":
        entries.append({"type": "assistant", "message": {"role": "assistant", "content": [work]}})
    entries.append(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "sent", "content": "ユーザーの画面へ表示した。"},
                ],
            },
        }
    )
    transcript = _write_transcript(tmp_path, entries)
    assert evidence.main([str(transcript)]) == 0
    events = read_jsonl(capsys)
    report = next(event for event in events if event.get("text") == "結果の報告")
    assert report["kind"] == ("assistant" if work_position in {"after", "next-entry"} else "final-result")
    assert (report.get("phase") == "commentary") is (work_position in {"after", "next-entry"})


def test_extracts_selected_events_in_order(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "依頼"}},
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "作業中"}]},
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tool-x", "is_error": True, "content": "失敗"}],
                },
            },
            {"type": "interrupt", "message": {"role": "user", "content": "中断"}},
            {
                "type": "user",
                "toolUseResult": {"status": "completed", "agentId": "agent-1", "summary": "完了報告"},
                "message": {"role": "user", "content": "<task-notification>内部通知</task-notification>"},
            },
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "最終結果"}]},
            },
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert [event["kind"] for event in events] == [
        "user",
        "assistant",
        "failed-tool",
        "interrupt",
        "agent-completion",
        "final-result",
    ]
    assert [event["sequence"] for event in events] == list(range(1, len(events) + 1))
    assert events[-1]["text"] == "最終結果"


def test_excludes_normal_tool_output_and_clips_failed_output(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "ok", "content": "通常出力" * 1000},
                        {
                            "type": "tool_result",
                            "tool_use_id": "bad",
                            "is_error": True,
                            "content": "エラー" * 1000,
                        },
                    ],
                },
            }
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert len(events) == 1
    assert events[0]["kind"] == "failed-tool"
    assert "通常出力" not in events[0]["text"]
    assert events[0]["text"].endswith("…[省略]")


def test_claude_failed_tool_keeps_corresponding_operation(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "call-1", "name": "Bash", "input": {"command": "rg foo"}},
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "call-1", "is_error": True, "content": "Exit code 1\n原因A"},
                    ],
                },
            },
        ],
    )

    failed = [event for event in evidence_extract.load_and_extract(str(transcript)) if event["kind"] == "failed-tool"]

    assert len(failed) == 1
    assert failed[0]["tool_name"] == "Bash"
    assert json.loads(failed[0]["operation"]) == {"command": "rg foo"}


@pytest.mark.parametrize("transcript_path", ["/not-found/session.jsonl", "relative/session.jsonl"])
def test_main_rejects_unreadable_transcript_path(
    transcript_path: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert evidence.main([transcript_path]) == 2

    assert read_jsonl(capsys) == [{"kind": "error", "text": f"対象記録を読み込めない: {transcript_path}"}]


def test_main_writes_jsonl_to_stdout(tmp_path: pathlib.Path, capsys) -> None:
    transcript = _write_transcript(
        tmp_path,
        [{"type": "user", "message": {"role": "user", "content": "入力"}}],
    )

    assert evidence.main([str(transcript)]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    lines = output.out.splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["kind"] == "record-provenance"
    assert json.loads(lines[0]) == {
        "kind": "user",
        "runtime_inserted": False,
        "text": "入力",
        "line": 1,
        "timestamp": None,
        "sequence": 1,
        "record": "claude:transcript",
    }


def test_claude_skill_injection_keeps_only_invocation_line(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "通常の依頼"}},
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Base directory for this skill: /plugin/skills/example\n# 長いスキル本文\n規範",
                        },
                        {"type": "text", "text": "同じ注入エントリの残余本文"},
                    ],
                },
            },
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert [event["kind"] for event in events] == ["user", "skill-invocation"]
    assert events[1]["text"] == "Base directory for this skill: /plugin/skills/example"
    assert "長いスキル本文" not in events[1]["text"]


def test_claude_normal_user_entry_keeps_multiple_text_blocks_in_order(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "最初の入力"},
                        {"type": "text", "text": "次の入力"},
                    ],
                },
            },
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert [event["text"] for event in events] == ["最初の入力", "次の入力"]


@pytest.mark.parametrize("field", ["isMeta", "turnCompanion"])
def test_claude_runtime_generated_user_entry_is_marked(field: str, tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "依頼"}},
            {"type": "user", field: True, "message": {"role": "user", "content": "[Image: original 2938x1682]"}},
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert [event.get("runtime_generated") for event in events] == [None, True]


def test_claude_queued_commands_keep_only_human_prompts(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "依頼"}},
            {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "origin": {"kind": "human"},
                    "prompt": "人間の割り込み",
                },
            },
            {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "origin": {"kind": "peer"},
                    "prompt": "peer通知",
                },
            },
            {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "origin": {"kind": "human"},
                    "commandMode": "task-notification",
                    "prompt": "タスク通知",
                },
            },
            {"type": "queue-operation", "prompt": "重複記録"},
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert [event["text"] for event in events] == ["依頼", "人間の割り込み"]


def test_unrelated_successful_codex_command_is_not_evidence(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "CommandExecution",
                        "status": "completed",
                        "aggregated_output": "通常出力",
                    },
                },
            }
        ],
    )

    assert not evidence_extract.load_and_extract(str(transcript))


def test_unsupported_nonempty_jsonl_returns_fallback(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(tmp_path, [{"type": "unknown", "payload": {"type": "unknown"}}])

    events = evidence_extract.load_and_extract(str(transcript))

    assert events == [
        {
            "sequence": 1,
            "kind": "fallback",
            "text": (
                "記録は読み込めたが形式を判定できないため抽出証拠を生成できない。"
                "自身のコンテキストにある会話履歴から評価し、記録から取得できない範囲を未検証と明記すること。"
            ),
        }
    ]


def test_default_output_line_points_at_source_transcript_line(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "依頼"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "作業中"}]}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "最終結果"}]}},
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert [event["line"] for event in events] == [1, 2, 3]
    raw_lines = transcript.read_text(encoding="utf-8").splitlines()
    for event in events:
        assert event["text"] in raw_lines[event["line"] - 1]


def test_final_result_skips_commentary_phase(tmp_path: pathlib.Path) -> None:
    commentary_only = _write_transcript(
        tmp_path,
        [
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "作業中"}],
                },
            }
        ],
    )

    assert evidence_extract.load_and_extract(str(commentary_only)) == [
        {"kind": "assistant", "text": "作業中", "phase": "commentary", "line": 1, "timestamp": None, "sequence": 1}
    ]

    with_final_answer = _write_transcript(
        tmp_path,
        [
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "完了"}],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "後続の中間報告"}],
                },
            },
        ],
    )

    assert [event["kind"] for event in evidence_extract.load_and_extract(str(with_final_answer))] == [
        "final-result",
        "assistant",
    ]


# test-copy-contract: session-review-evidenceの解析登録を起動側の全エンジンと比べ、記録の未対応を検出する。
def test_extractor_runtimes_match_supported_engines() -> None:
    assert set(evidence_extract.RUNTIME_EXTRACTORS) == backends.SUPPORTED_ENGINES


def test_long_assistant_text_is_clipped_but_keeps_improvement_note(tmp_path: pathlib.Path) -> None:
    body = "本文" * 1500
    note = "気付いた改善点: メインの改善点。"
    texts = [body, body + "\n" + note, body + "\n気付いた改善点:\n- 一つ目\n  - 詳細\n- 二つ目\n\n終わり"]
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
            for text in texts
        ],
    )

    events = evidence_extract.load_and_extract(str(transcript))

    assert events[0]["text"] == body[:2000] + "…[省略]"
    assert note in events[1]["text"]
    assert events[2]["text"].endswith("…[省略]\n気付いた改善点: 一つ目 - 詳細\n気付いた改善点: 二つ目")


def test_bundle_shortens_report_copies_but_detail_keeps_the_original(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    asks = {"type": "user", "message": {"role": "user", "content": "確認する"}}
    status = "進捗: 統合前の検証"
    report = {"type": "assistant", "message": {"role": "assistant", "content": status}}
    distinct = {"type": "assistant", "message": {"role": "assistant", "content": "検証結果: 2件合格"}}
    transcript = _write_transcript(tmp_path, [asks, report, report, distinct, asks, report])
    bundle = tmp_path / "bundle"
    bundle.mkdir()

    assert evidence.main([str(transcript), "--bundle", str(bundle)]) == 0
    capsys.readouterr()
    conversations = [json.loads(line) for line in (bundle / "conversation.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [event["text"] for event in conversations if event["kind"] == "utterance"] == [
        "確認する",
        status,
        "検証結果: 2件合格",
        "確認する",
        status,
    ]
    assert evidence.main([str(transcript), "--detail", "main:3"]) == 0
    assert status in capsys.readouterr().out


@pytest.mark.usefixtures("local_time_jst")
def test_query_uses_local_timestamp(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    stamp = "2026-12-12T11:46:12Z"
    transcript = _write_transcript(
        tmp_path, [{"type": "user", "timestamp": stamp, "message": {"role": "user", "content": stamp}}]
    )
    assert evidence.main([str(transcript), "--grep", stamp]) == 0
    match = next(item for item in read_jsonl(capsys) if item["kind"] == "match")
    assert match["timestamp"] == "2026-12-12T20:46:12+09:00"
    assert stamp in match["text"]


def test_without_observation_boundary_output_is_unchanged(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            timestamped_entry("2026-09-01T00:00:01Z", "先行記録"),
            timestamped_entry("2026-09-01T00:00:03Z", "後続記録"),
        ],
    )

    assert evidence.main([str(transcript)]) == 0

    assert [event["text"] for event in read_jsonl(capsys)] == ["先行記録", "後続記録"]


def test_invalid_observation_boundary_returns_exit_code_two(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    transcript = _write_transcript(tmp_path, [timestamped_entry("2026-09-01T00:00:01Z", "記録")])

    assert evidence.main([str(transcript), "--observation-boundary", "not-a-timestamp"]) == 2

    assert read_jsonl(capsys) == [{"kind": "error", "text": "観測境界が不正: not-a-timestamp"}]


def _option_help(option: str) -> str:
    return next(action.help or "" for action in evidence._build_parser()._actions if option in action.option_strings)


@pytest.mark.parametrize("option", ["--scan-claude-projects", "--scan-codex-history"])
def test_scan_help_names_the_options_a_scan_requires(tmp_path, capsys, option):
    assert evidence.main([option, str(tmp_path), "--tool-calls"]) == 2
    required = [
        part for part in json.loads(capsys.readouterr().out)["next_action"].replace("を", "・").split("・") if part[:2] == "--"
    ]
    assert len(required) == 4
    assert not [name for name in required if name not in _option_help(option)]


def test_query_help_states_where_since_and_summary_only_apply():
    since = _option_help("--since")
    assert not [
        name for name in ("--grep", "--user-events", "--delivery-reposts", "--tool-calls", "--scan-") if name not in since
    ]
    supported, _, unsupported = _option_help("--summary-only").partition("（")
    assert "--grep" in supported and "--stats" in supported and "--user-events" not in supported
    assert not [name for name in ("--user-events", "--detail", "--hook-notices") if name not in unsupported]
