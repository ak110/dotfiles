import pytest

from agent_toolkit._atk.wi import formatters as _formatters  # noqa: E402
from agent_toolkit._atk.wi import sections, uwi_thread
from agent_toolkit._testing.wi_bodies import question_json


@pytest.mark.parametrize("kind", ["awi", "uwi"])
def test_summary_accepts_leading_bom_and_preserves_body_character(kind: str) -> None:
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


def _asked_again(first: uwi_thread.Thread, *, answered: bool) -> str:
    posts = [
        *first.posts,
        uwi_thread.user_post("A"),
        uwi_thread.agent_post("", kind="question", question=_question("次はどうしますか？")),
    ]
    thread = first.with_posts([*posts, uwi_thread.user_post("B")] if answered else posts)
    return f"---\ntype: uwi\n---\n{thread.render()}"


def _question(text: str) -> uwi_thread.QuestionInput:
    return uwi_thread.question_input_from_json(question_json(text), source_name="q")[0]


@pytest.mark.parametrize("answered", [True, False])
@pytest.mark.parametrize("report", [True, False])
def test_uwi_asked_again_is_titled_by_the_current_question(report: bool, answered: bool) -> None:
    first = (
        uwi_thread.new_report_thread("# 報告: 調べた")
        if report
        else uwi_thread.new_question_thread(_question("最初の問いですか？"))
    )
    text = _asked_again(first, answered=answered)
    assert _formatters.uwi_body_summary(text, 500) == "# 次はどうしますか？"
    assert sections.title(text) == "次はどうしますか？"
    single = f"---\ntype: uwi\n---\n{first.render()}"
    assert sections.title(single) == first.title
