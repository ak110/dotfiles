from __future__ import annotations

import pathlib
import re

import pytest

from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_support import _write_detail_entry

_QUOTATION = "## ユーザー発言の逐語引用\n\n出所の一行目。\n出所の二行目。\n\n> 引用の一行目。\n> 引用の二行目。\n"


def _shown(tmp_path: pathlib.Path, metadata: str, body: str) -> str:
    _write_detail_entry(tmp_path, f"---\n{metadata}\n---\n\n{body}")
    detail = wi_operations.Operations(tmp_path).detail("inbox", "entry.md")
    assert detail["content_html"].endswith(detail["body_html"])
    return detail["body_html"]


def _separate(rendered: str, subject: str) -> bool:
    between = re.search(rf"{subject}の一行目。(.*?){subject}の二行目。", rendered, re.DOTALL)
    assert between is not None
    assert between.group(1).strip() in {"", "<br>", "<br />"}
    return "<br" in between.group(1)


def test_only_user_posts_keep_line_breaks(tmp_path: pathlib.Path) -> None:
    question = uwi_thread.QuestionInput(
        question="直しますか？",
        choices=(uwi_thread.Choice("はい"), uwi_thread.Choice("いいえ")),
        body=f"質問の一行目。\n質問の二行目。\n\n{_QUOTATION}",
    )
    thread = uwi_thread.new_question_thread(question)
    reply = "返信の一行目。\n返信の二行目。\n\n> 抜粋の一行目。\n> 抜粋の二行目。\n\n- 項目の一行目。\n  項目の二行目。\n\n```\na\nb\n```\n"
    answer = uwi_thread.agent_post("担当の一行目。\n担当の二行目。", kind=uwi_thread.KIND_REPLY)
    rendered = _shown(tmp_path, "type: uwi", thread.with_posts([*thread.posts, uwi_thread.user_post(reply), answer]).render())
    assert {name: _separate(rendered, name) for name in ("質問", "出所", "引用", "返信", "抜粋", "項目", "担当")} == {
        "質問": False,
        "出所": False,
        "引用": True,
        "返信": True,
        "抜粋": True,
        "項目": True,
        "担当": False,
    }
    assert "<pre><code>a\nb\n</code></pre>" in rendered
    assert rendered.count("<blockquote>") == 2 and "<li>項目" in rendered


@pytest.mark.parametrize(
    ("metadata", "body_kept"),
    [("type: awi", True), ("type: awi\nsource: session-review", False), ("type: awi\ndetailed: true", False)],
    ids=["as-submitted", "written-by-agent", "detailed"],
)
def test_awi_keeps_line_breaks_only_in_user_text(tmp_path: pathlib.Path, metadata: str, body_kept: bool) -> None:
    body = (
        f"# 依頼\n\n本文の一行目。\n本文の二行目。\n\n{_QUOTATION}\n## 処理結果\n\n結果の一行目。\n結果の二行目。\n\n"
        "## ユーザーコメント\n\nコメントの一行目。\nコメントの二行目。\n"
    )
    rendered = _shown(tmp_path, metadata, body)
    assert {name: _separate(rendered, name) for name in ("本文", "出所", "引用", "結果", "コメント")} == {
        "本文": body_kept,
        "出所": False,
        "引用": True,
        "結果": False,
        "コメント": True,
    }


def test_attached_markdown_joins_lines() -> None:
    rendered = wi_operations.render_content("---\ntype: awi\n---\n\n添付の一行目。\n添付の二行目。\n")
    assert not _separate(rendered, "添付")
