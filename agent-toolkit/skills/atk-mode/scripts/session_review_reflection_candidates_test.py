import json
import pathlib

import pytest
import session_review_evidence as evidence
import session_review_prepare as prepare
from agent_toolkit._testing import session_evidence_support as support
from agent_toolkit._testing.session_review_prepare_support import _FIXED_NOW, _bundle_rows, _work_dir
from agent_toolkit._testing.session_review_prepare_support import _isolate_failure_ledger as _isolate_failure_ledger

_STAMP = "2026-10-19T00:00:00Z"
_REFLECTION = "振り返り候補: 試験の結果を見落とした（観測: 2行目、案: 結果を比較する）"
_IMPROVEMENT = "気付いた改善点: 従来の改善点"
_SEND = "mcp__plugin_agent-toolkit_agents_server__send_to_user"


def _report(long: bool, bullet: bool) -> str:
    return "\n".join(
        [
            "    振り返り候補: 冒頭の字下げされたコード",
            "本文" * (1100 if long else 2),
            "> 振り返り候補: 引用",
            "```text",
            "振り返り候補: コード",
            "```",
            "\t振り返り候補: 字下げされたコード",
            _IMPROVEMENT,
            "- ~~~md",
            "  振り返り候補: 箇条書き内のコード",
            "  ~~~",
            ("- " if bullet else "") + _REFLECTION,
        ]
    )


def _assert_prepare(args: list[str], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], *, long: bool) -> None:
    assert prepare.main([*args, "--work-dir", str(_work_dir(tmp_path))], now=_FIXED_NOW) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["improvement_lines"] == [_IMPROVEMENT]
    assert result["reflection_candidate_lines"] == [_REFLECTION]
    candidate_text = pathlib.Path(result["candidates_path"]).read_text(encoding="utf-8")
    assert "## 取り込んだ改善点" in candidate_text and _IMPROVEMENT in candidate_text
    assert "## 取り込んだ振り返り候補" in candidate_text and "振り返り候補: 試験の結果" in candidate_text
    reported = [row for row in _bundle_rows(result, "timeline.jsonl") if row.get("reported_reflection_candidates")]
    assert len(reported) == 1
    assert reported[0]["reported_reflection_candidates"] == [_REFLECTION]
    assert _REFLECTION in reported[0]["text"] and _IMPROVEMENT in reported[0]["text"]
    if long:
        assert "振り返り候補: 箇条書き内のコード" not in reported[0]["text"]
    assert evidence.main([*args, "--reported-improvements"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["text"] for row in lines if row["kind"] == "reported-improvement"] == [_IMPROVEMENT]
    assert [row["text"] for row in lines if row["kind"] == "reported-reflection-candidate"] == [_REFLECTION]


@pytest.mark.parametrize("mode", ["ordinary", "send"])
@pytest.mark.parametrize("long", [False, True])
@pytest.mark.parametrize("bullet", [False, True])
def test_claude_reflection_candidates(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], mode: str, long: bool, bullet: bool
) -> None:
    path = tmp_path / "77777777-1111-4222-8333-444444444441.jsonl"
    body = _report(long, bullet)
    entries = [support.timestamped_entry(_STAMP, "振り返り候補: ユーザーの入力は報告ではない")]
    if mode == "send":
        entries.append(support.claude_call(_STAMP, "tool-reflect", _SEND, {"message": body}))
    else:
        entries.append(
            {
                "type": "assistant",
                "timestamp": _STAMP,
                "message": {"role": "assistant", "content": [{"type": "text", "text": body}]},
            }
        )
    support.write_jsonl(path, entries)
    _assert_prepare(["--transcript", str(path)], tmp_path, capsys, long=long)


@pytest.mark.parametrize("phase", ["commentary", "final_answer"])
def test_codex_reflection_candidates(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str
) -> None:
    thread = "019900aa-bbbb-7ccc-8ddd-eeeeeeeeeeee"
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    path = codex_home / "sessions" / "2026" / "10" / "19" / f"rollout-test-{thread}.jsonl"
    support.write_jsonl(
        path,
        [
            support.codex_item(
                _STAMP,
                {
                    "type": "function_call",
                    "name": _SEND,
                    "call_id": "fake",
                    "arguments": '{"message":"振り返り候補: 存在しない送達"}',
                },
            ),
            support.codex_item(_STAMP, {"type": "function_call_output", "call_id": "fake", "output": '{"ok":true}'}),
            support.codex_item(
                _STAMP,
                {
                    "type": "message",
                    "role": "assistant",
                    "phase": phase,
                    "content": [{"type": "output_text", "text": _report(True, True)}],
                },
            ),
        ],
    )
    _assert_prepare(["--codex-thread-id", thread], tmp_path, capsys, long=True)
