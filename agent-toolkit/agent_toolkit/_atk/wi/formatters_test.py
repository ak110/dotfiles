"""`formatters`モジュールの本文要約におけるBOMと本文文字の保持のテスト。"""

import pytest

from agent_toolkit._atk.wi import formatters as _formatters  # noqa: E402  # pylint: disable=wrong-import-position

# `parse_alert_keys`のテストは`alerts_test.py`側で公開関数`existing_alert_keys`
# 経由で行う（private関数直接テストを避けるため。`agent-basics:writing-standards`の
# `references/testing-design.md`「private関数の直接テスト禁止」節参照）。


@pytest.mark.parametrize("kind", ["awi", "uwi"])
def test_summary_accepts_leading_bom_and_preserves_body_character(kind: str) -> None:
    """先頭BOMの有無で要約が一致し、本文内のU+FEFFを保持する。"""
    body = "表\ufeff題" if kind == "awi" else "## 質問\n\n表\ufeff題\n\n## 回答\n"
    text = f"---\ntype: {kind}\n---\n\n{body}\n"
    summarize = _formatters.body_summary if kind == "awi" else _formatters.uwi_body_summary
    assert summarize("\ufeff" + text) == summarize(text) == "表\ufeff題"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("前置き\n\n## 質問\n\n<!-- コメント -->\n\n質問はこれか？\n\n## 回答\n", "質問はこれか？"),
        ("## 質問\n\n~~~md\n## 外の節ではない\n例\n~~~\n\nこれは問いか？\n", "これは問いか？"),
        ("<!--\n```\n## 質問\nここは注記\n-->\n## 質問\n本当の問いか？\n", "本当の問いか？"),
        ("```md\n# 見出しの例\n```\n\n## 旧形式\n\n旧形式で進むか？", "旧形式で進むか？"),
        ("## 質問\n\n<!-- 問いの説明 -->\n\n## 判断材料\n後ろの説明\n", ""),
        ("", ""),
    ],
)
def test_uwi_summary_skips_comments_and_code_outside_first_question(body: str, expected: str) -> None:
    text = "---\ntype: uwi\n---\n\n" + body
    assert _formatters.uwi_body_summary(text, 500) == expected
