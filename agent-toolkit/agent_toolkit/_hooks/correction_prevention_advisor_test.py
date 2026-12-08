import json
import pathlib

import pytest

from agent_toolkit._hooks import correction_prevention_advisor, norm_excuse_gate, stop

_SESSION = "661afa20-8582-4387-91e0-171d1306efdb"
_UTTERANCE = "再発防止をしないのは再発するからダメって毎日指摘してるんだけど。"
_NOTICE = "`再発防止:`の行がありません"
# 2026-12-06 21:41の最終応答の一節（逐語）。既存の言い回しの検知が一致しなかった。  pyfltr: allow-comment
_EXCUSE_2141 = (
    "- 規範はもうある。bugfix の問い3には「構造を無くす・単純にする案を必ず比べる」と書いてある。"
    "足りなかったのは私がこれを当てていなかったことなので、条文は足さない。"
)
_REPORT = "mcp__plugin_agent-toolkit_agents_server__send_to_user"


def _assistant_text(text: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def _delivered(text: str) -> list[dict]:
    return [
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": _REPORT, "id": "s1", "input": {"message": text}}]},
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "s1",
                        "is_error": False,
                        "content": [{"type": "text", "text": '{"ok":true}'}],
                    }
                ]
            },
        },
    ]


def _write(path: pathlib.Path, *, classification: str = "分類: 是正", extra: list[dict] | None = None, tail: str = "") -> None:
    entries = [
        {"type": "user", "origin": {"kind": "human"}, "uuid": "h1", "message": {"content": _UTTERANCE}},
        _assistant_text(f"発話の理解: 再発防止の不足の指摘。\n{classification}"),
        *(extra or []),
    ]
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries) + tail, encoding="utf-8")


def _payload(path: pathlib.Path, final: str, **extra: object) -> str:
    return json.dumps(
        {
            "session_id": _SESSION,
            "transcript_path": str(path),
            "cwd": str(path.parent),
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "last_assistant_message": final,
            **extra,
        },
        ensure_ascii=False,
    )


def _warns(path: pathlib.Path, final: str, **extra: object) -> bool:
    decision, body = correction_prevention_advisor.evaluate(_payload(path, final, **extra))
    assert (decision == "notify") is bool(body)
    return _NOTICE in body


def test_warns_on_the_reported_excuse_that_the_phrase_check_missed(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "transcript.jsonl"
    final = f"## 再発防止\n\n{_EXCUSE_2141}"
    _write(path, extra=[_assistant_text(final)])
    assert norm_excuse_gate.find_excuse(final) is None
    result = stop.evaluate(_payload(path, final))
    output = result["hookSpecificOutput"]
    assert isinstance(output, dict)
    context = output["additionalContext"]
    assert _NOTICE in context
    assert "`自動検出`" in context
    assert "handle-rule-failure" in context
    assert "decision" not in result


@pytest.mark.parametrize(
    "line",
    [
        "再発防止: 引き継ぎ: 担当lane-02へ渡した。次に確かめる問いは分類の記録の有無",
        "- 再発防止: 処置済み: 既定値の試験を追加し、修正前に失敗することを確かめた",
        "**再発防止:** 自動検出: 書き漏れをStopで警告する。文書: bugfixの記録に1行を加える",
    ],
)
def test_line_with_kind_and_summary_is_accepted(tmp_path: pathlib.Path, line: str) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path)
    assert not _warns(path, f"直しました。\n{line}")


@pytest.mark.parametrize(
    "final",
    [
        "直しました。\n再発防止: 処置済み",
        "直しました。\n再発防止: 自動検出: 警告する。文書。",
        "直しました。\n> 再発防止: 処置済み: 引用した過去の報告",
        "直しました。\n```text\n再発防止: 文書: 例示\n```",
        "直しました。\n再発防止: 今後気を付けます",
        "直しました。\n再発防止: 手順: 小さな変更では退避を作らない。遠隔ホストの一時物は同じスクリプトで消す",
    ],
)
def test_kind_only_quoted_or_kindless_line_counts_as_missing(tmp_path: pathlib.Path, final: str) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path)
    assert _warns(path, final)


def test_line_in_delivered_report_is_accepted(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path, extra=_delivered("原因と処置です。\n再発防止: 自動検出: 書き漏れをStopで警告する"))
    assert not _warns(path, "以上です。")


@pytest.mark.parametrize("classification", ["分類: 要望", "分類: 非是正", ""])
def test_turn_without_correction_is_not_checked(tmp_path: pathlib.Path, classification: str) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path, classification=classification)
    assert not _warns(path, "完了しました。")


def test_unreadable_or_incomplete_transcript_is_not_checked(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path, tail='{"type": "assistant", "message": ')
    assert not _warns(path, "完了しました。")
    assert not _warns(tmp_path / "missing.jsonl", "完了しました。")


@pytest.mark.parametrize("extra", [{"agent_id": "sub-1"}, {"stop_hook_active": True}])
def test_subagent_and_continued_stop_are_not_checked(tmp_path: pathlib.Path, extra: dict) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path)
    assert not _warns(path, "完了しました。", **extra)
