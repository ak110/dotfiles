from __future__ import annotations

import pytest

from agent_toolkit._agents_server import launch_prompts, result_contract, state
from agent_toolkit._common import task_documents

_HEAD = "a" * 40
_ASPECTS = """読者別探索: 文章成果物なし
前回確認版HEAD: なし
再レビュー: 不要（指摘なし）
20261223-000000-001.md 完成条件1: 達成 — 根拠: a.py:1と試験の成功"""
_REMAINING = "\n残る経路: 保存が失われる — 画面とCLIの保存を追った／なし"


def _reason(tmp_path, message: str) -> str | None:
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "exec-review")
    prompt = f"次の文書の手順を実行せよ（出所: {role}）。\n入力:\n対象HEAD: {'b' * 40}\n"
    session = state.SessionState("exec-review", str(tmp_path), prompt=prompt)
    return result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message})


@pytest.mark.parametrize("remaining", ["", _REMAINING])
@pytest.mark.parametrize("layout", ["plain", "fenced", "saved", "saved-former"])
def test_accepts_every_layout_of_a_finished_review(tmp_path, layout: str, remaining: str) -> None:
    """追送で変わった対象HEADとの違いは、委譲元が受け取ってから確かめる。  pyfltr: allow-comment"""
    message = f"状態: completed\nレビューHEAD: {_HEAD}\n未解決の指摘数: 0\n{_ASPECTS}{remaining}"
    original = tmp_path / "result.md"
    original.write_text(message, encoding="utf-8")
    layouts = {
        "plain": message,
        "fenced": f"```text\n{message}\n```",
        "saved": f"状態: completed\nレビュー結果のファイル: {original}",
        "saved-former": f"状態: completed\n正式原本: {original}",
    }
    assert _reason(tmp_path, layouts[layout]) is None


@pytest.mark.parametrize(
    "aspects", ["再レビュー: 不要（指摘なし）", "読者別探索: 未実施（変更した文書が5件ある）\n再レビュー: 不要（指摘なし）"]
)
@pytest.mark.parametrize("saved", [False, True])
def test_review_with_an_aspect_not_done_is_asked_to_continue(tmp_path, aspects: str, saved: bool) -> None:
    message = f"状態: completed\nレビューHEAD: {_HEAD}\n{aspects}"
    if saved:
        original = tmp_path / "result.md"
        original.write_text(message, encoding="utf-8")
        message = f"状態: completed\nレビュー結果のファイル: {original}"
    reason = _reason(tmp_path, message)
    assert reason is not None and reason.endswith("読者別探索")


@pytest.mark.parametrize(
    "message",
    ["続行できない区分: owner_input\n続行できない理由: 対象ブランチを取得できない", "状態: completed\n結果: 質問への回答"],
)
def test_only_a_review_result_is_checked_for_aspects(tmp_path, message: str) -> None:
    assert _reason(tmp_path, message) is None
