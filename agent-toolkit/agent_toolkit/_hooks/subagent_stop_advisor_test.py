"""`SubagentStop`の助言フックの構造的な完了判定を検証する。"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._hooks import subagent_stop_advisor as advisor
from agent_toolkit._testing.helpers import auto_message_opening_attributes


def _minimal_report() -> str:
    return """status: completed
要約: 完了
コミット一覧:
- aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
検証結果:
- pytest: 終了コード0、警告0件
レビュー:
- 実行レビュー担当: 完了
指摘:
- 指摘なし
計画検査: 完了条件を満たす
続行できない理由:
- なし
"""


def _payload(report: str = "完了") -> dict[str, object]:
    return {
        "session_id": "session",
        "agent_id": "agent",
        "agent_transcript_path": "/tmp/agent.jsonl",
        "last_assistant_message": report,
    }


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(_payload(_minimal_report()), id="minimal-executor-report"),
        pytest.param(_payload("完了"), id="short-report"),
        pytest.param(_payload("Done here."), id="english-report"),
        pytest.param(_payload("完了報告を確認した。"), id="japanese-report"),
        pytest.param({**_payload(), "last_assistant_message": {"status": "completed"}}, id="non-string-report"),
        pytest.param({**_payload(""), "stop_hook_active": True}, id="recursive-hook"),
        pytest.param({**_payload(_minimal_report()), "turn_id": "turn-1"}, id="codex-report"),
    ],
)
def test_nonempty_report_is_allowed_silently(payload: dict[str, object], capsys: pytest.CaptureFixture[str]) -> None:
    assert advisor.main(json.dumps(payload)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("extra", [{}, {"turn_id": "turn-1"}], ids=["claude", "codex"])
def test_empty_completion_report_warns(extra: dict[str, object], capsys: pytest.CaptureFixture[str]) -> None:
    assert advisor.main(json.dumps({**_payload("  \n"), **extra})) == 0

    decision = json.loads(capsys.readouterr().out)
    assert "decision" not in decision
    assert auto_message_opening_attributes(decision["systemMessage"]) == {
        "source": "subagent-stop",
        "kind": "warn",
    }
    assert "本文が空" in decision["systemMessage"]
    assert "成果・判断・未達" in decision["systemMessage"]


def test_pending_child_with_nonempty_report_is_approved(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = tmp_path / "agent.jsonl"
    entries = [
        {
            "type": "assistant",
            "isSidechain": True,
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "toolu_child", "name": "Agent", "input": {}}],
                "stop_reason": "tool_use",
            },
        },
        {
            "type": "user",
            "isSidechain": True,
            "toolUseResult": {"isAsync": True, "agentId": "child-agent"},
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_child",
                        "content": [{"type": "text", "text": "Async agent launched successfully"}],
                    }
                ],
            },
        },
    ]
    transcript.write_text("".join(f"{json.dumps(entry, ensure_ascii=False)}\n" for entry in entries), encoding="utf-8")

    payload = {**_payload(_minimal_report()), "agent_transcript_path": str(transcript)}
    assert advisor.main(json.dumps(payload, ensure_ascii=False)) == 0
    assert capsys.readouterr().out == ""


def test_invalid_payload_fails_open(capsys: pytest.CaptureFixture[str]) -> None:
    assert advisor.main("not json") == 0
    assert advisor.main("[]") == 0
    assert capsys.readouterr().out == ""
