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
# 2026-12-08 17:07の最終応答の`再発防止:`の行（逐語）。何も変えずに区分`処置済み`で閉じていた。  pyfltr: allow-comment
_PREVENTION_1707 = (
    "再発防止: 処置済み: 自動リセットをONにする設定には、上限まで使ってよいという意図が込められています。"
    "それなのに起草では閾値の停止を動かせない前提として扱い、リセット権を使う時点のほうをそれに合わせていました。"
    "既存の保護を残すかどうかは、必要性で比べ直すという規範がWI起草の手順に既にあります。"
    "今回はそれを当てていなかっただけなので、規範は足していません。"
)
# 2026-12-08 16:40の`再発防止:`の行（逐語の抜粋）。引継先の無い`引き継ぎ`だった。  pyfltr: allow-comment
_PREVENTION_1640 = (
    "再発防止: 引き継ぎ: 介入の手順はすでに、発話をそのまま送り分析は注記に添える形を定めていました。"
    "私はそれを使わず、手段の選択を「認可」の確認として尋ねてしまいました。確認区分の検査はその申告を信じて通しています。"
    "検査を厳しくするか、文言を直すかはまだ決めていません。この件はWIにも登録していないので、今は記録が無い状態です。"
)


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


def _edit_call(tool_use_id: str = "e1") -> list[dict]:
    return [
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Edit", "id": tool_use_id, "input": {"file_path": "/a.py"}}]},
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id, "is_error": False, "content": "ok"}]},
        },
    ]


def _review_start(tool_use_id: str = "r1", review_session_id: str = "rev-1") -> list[dict]:
    return [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "mcp__plugin_agent-toolkit_agents_server__start",
                        "id": tool_use_id,
                        "input": {"mode": "task", "subagent_md_path": "recurrence-review"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "is_error": False,
                        "content": [{"type": "text", "text": json.dumps({"session_id": review_session_id})}],
                    }
                ]
            },
        },
    ]


def _write(
    path: pathlib.Path,
    *,
    classification: str = "分類: 是正",
    extra: list[dict] | None = None,
    tail: str = "",
    changed: bool = True,
) -> None:
    entries = [
        {"type": "user", "origin": {"kind": "human"}, "uuid": "h1", "message": {"content": _UTTERANCE}},
        _assistant_text(f"発話の理解: 再発防止の不足の指摘。\n{classification}"),
        *(_edit_call() if changed else []),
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
        "再発防止: 引き継ぎ: 20261208-161312-001.mdへ渡した。次に確かめる問いは分類の記録の有無",
        "再発防止: 被覆: f844dba55の警告が今回の書き漏れを止めた",
        "- 再発防止: 原因の除去: 既定値の試験を追加し、修正前に失敗することを確かめた",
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
        f"直しました。\n{_PREVENTION_1707}",
        f"直しました。\n{_PREVENTION_1640}",
        "直しました。\n再発防止: 自動検出: 警告する。被覆: 既存の検査が防ぐ",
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


def test_warning_after_large_record(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path, extra=[{"type": "api-request-blob", "data": "a" * (2**20 + 1)}])
    assert _warns(path, "以上です。")


def test_unstarted_review_guides_review_first_and_skips_proposal_turn(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path, changed=False)
    assert not _warns(path, "方針案です。この方向で進めてよいでしょうか。")

    _write(path, changed=True)
    decision, body = correction_prevention_advisor.evaluate(_payload(path, "直しました。"))
    assert decision == "notify"
    assert "recurrence-review.parent.md" in body
    assert "合格前の応答や待機の伝言には書かない" in body
    assert "handle-rule-failure" in body


def test_correction_persists_across_approval_turn_until_mutation(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "transcript.jsonl"
    entries = [
        {"type": "user", "origin": {"kind": "human"}, "uuid": "h1", "message": {"content": _UTTERANCE}},
        _assistant_text("発話の理解: 再発防止の指摘。\n分類: 是正\n方針案を示します。"),
        {"type": "user", "origin": {"kind": "human"}, "uuid": "h2", "message": {"content": "OK"}},
        _assistant_text("発話の理解: 方針案の承認。\n分類: 承認"),
        *_edit_call("e2"),
    ]
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    decision, body = correction_prevention_advisor.evaluate(_payload(path, "変更しました。"))
    assert decision == "notify"
    assert "recurrence-review.parent.md" in body


def test_review_started_suppresses_while_pending_and_uses_original_fix_after(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._hooks import agents_server_observations

    pending = ["rev-1"]
    monkeypatch.setattr(agents_server_observations, "pending_session_ids", lambda *_a, **_kw: list(pending))

    path = tmp_path / "transcript.jsonl"
    _write(path, extra=_review_start())
    assert not _warns(path, "検収の結果を待ちます。")

    pending.clear()
    decision, body = correction_prevention_advisor.evaluate(_payload(path, "修正を完了しました。"))
    assert decision == "notify"
    assert "recurrence-review.parent.md" not in body
    assert "報告に含めてください" in body
    assert "handle-rule-failure" in body


def test_send_message_to_existing_review_session_counts_as_review(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "transcript.jsonl"
    entries = [
        {"type": "user", "origin": {"kind": "human"}, "uuid": "h1", "message": {"content": _UTTERANCE}},
        _assistant_text("発話の理解: 指摘1。\n分類: 是正"),
        *_edit_call("e1"),
        *_review_start("r1", "rev-1"),
        _assistant_text("直しました。\n再発防止: 自動検出: 試験を追加した"),
        {"type": "user", "origin": {"kind": "human"}, "uuid": "h2", "message": {"content": "別の指摘です"}},
        _assistant_text("発話の理解: 指摘2。\n分類: 是正"),
        *_edit_call("e2"),
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "mcp__plugin_agent-toolkit_agents_server__send_message",
                        "id": "sm1",
                        "input": {"session_id": "rev-1", "message": "追加の検収をお願いします"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "sm1", "is_error": False, "content": "ok"}]},
        },
    ]
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    decision, body = correction_prevention_advisor.evaluate(_payload(path, "修正を完了しました。"))
    assert decision == "notify"
    assert "recurrence-review.parent.md" not in body
    assert "報告に含めてください" in body
