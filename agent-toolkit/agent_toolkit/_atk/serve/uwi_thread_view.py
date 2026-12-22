"""スレッド形式のUWIを、atk serveの詳細画面の会話として表示する値にする。  pyfltr: allow-comment"""

from __future__ import annotations

import html
import re
from collections.abc import Callable

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._common import display_time

_SOURCE_MARK = re.compile(r"^\[出所: なし\]\s*")

_AUTHOR_LABELS = {uwi_thread.AUTHOR_AGENT: "エージェント", uwi_thread.AUTHOR_USER: "あなた"}

LATEST_POST_ID = "uwi-latest-post"
"""開いた直後に表示域へ出す最新のエージェントの投稿の要素ID。  pyfltr: allow-comment"""


def reason_text(reason: str) -> str:
    """尋ねる理由の表示から`[出所: なし]`の印を除く（ユーザー要件の出所は判断に使うため残す）。  pyfltr: allow-comment"""
    return _SOURCE_MARK.sub("", reason.strip())


def verification_shown(verification: str | None) -> bool:
    return bool(verification and verification.strip() and not verification.strip().startswith("不要"))


def render_html(thread: uwi_thread.Thread, render_markdown: Callable[[str], str], *, closed: bool = False) -> str:
    """表題と、投稿者と時刻の付いた投稿を時系列に並べたHTMLを返す。  pyfltr: allow-comment"""
    # 回答を待つ問いの選択肢だけを開いて見せ、答え終えた問いと閉じた後の選択肢は畳む。  pyfltr: allow-comment
    current = thread.latest_question_index() if thread.awaiting_answer() and not closed else None
    agent_indexes = [index for index, post in enumerate(thread.posts) if post.is_agent]
    # 2件以上のやりとりでは、開いた直後に最新のエージェントの投稿へ移れるよう印を付ける。  pyfltr: allow-comment
    latest_agent = agent_indexes[-1] if len(thread.posts) >= 2 and agent_indexes else None
    parts = [f"<h1>{html.escape(thread.title)}</h1>", '<ol class="uwi-thread" aria-label="やりとり">']
    for index, post in enumerate(thread.posts):
        author = _AUTHOR_LABELS.get(post.author, post.author)
        moment = display_time.format_display_iso(post.at)
        # 投稿の種類は投稿者・選択肢・状態で区別できるため表示しない。classは種類を残す。  pyfltr: allow-comment
        classes = f"uwi-post uwi-post-{html.escape(post.author)} uwi-post-kind-{html.escape(post.kind)}"
        anchor = f' id="{LATEST_POST_ID}" tabindex="-1"' if index == latest_agent else ""
        parts.append(f'<li class="{classes}" data-post-id="{html.escape(post.id)}"{anchor}>')
        parts.append(
            '<p class="uwi-post-header">'
            f'<span class="uwi-post-author">{html.escape(author)}</span>'
            f'<time datetime="{html.escape(post.at)}">{html.escape(moment)}</time>'
            "</p>"
        )
        if post.kind == uwi_thread.KIND_QUESTION and post.question:
            # 表題と同じ1件目の問いは見出しで読めるため繰り返さない。  pyfltr: allow-comment
            if index > 0 or post.question != thread.title:
                parts.append(f'<p class="uwi-post-question-text">{html.escape(post.question)}</p>')
            if post.reason and post.reason.strip():
                parts.append(f'<p class="uwi-post-reason"><span>尋ねる理由: </span>{html.escape(reason_text(post.reason))}</p>')
            if verification_shown(post.verification):
                parts.append(
                    f'<div class="uwi-post-verification"><p>確かめ方:</p>{render_markdown(post.verification or "")}</div>'
                )
        if post.body.strip():
            parts.append(f'<div class="uwi-post-body">{render_markdown(post.body)}</div>')
        # 回答を待つ問いの説明のない選択肢は回答欄のボタンと重複するため並べない。  pyfltr: allow-comment
        described = any(choice.description for choice in post.choices)
        if post.kind == uwi_thread.KIND_QUESTION and post.choices and (index != current or described):
            if index != current:
                parts.append('<details class="uwi-post-past-choices"><summary class="ui-summary">選択肢</summary>')
            parts.append('<ul class="uwi-post-choices" aria-label="選択肢">')
            for choice in post.choices:
                description = (
                    f'<span class="uwi-choice-description">{html.escape(choice.description)}</span>'
                    if choice.description
                    else ""
                )
                parts.append(f'<li><span class="uwi-choice-label">{html.escape(choice.label)}</span>{description}</li>')
            parts.append("</ul>" if index == current else "</ul></details>")
        parts.append("</li>")
    parts.append("</ol>")
    # 返事のないまま閉じたUWIでは、処理結果だけが答えになる。  pyfltr: allow-comment
    if closed and thread.posts and not thread.posts[-1].is_agent and thread.tail.strip():
        parts.append(render_markdown(thread.tail))
    return "".join(parts)


def detail_fields(body: str, render_markdown: Callable[[str], str], *, closed: bool = False) -> dict[str, object] | None:
    """スレッド形式の本文なら、詳細のAPIへ足す値を返す。旧形式は`None`を返す。

    `answer`は次のエージェントの投稿がまだない最新のユーザー投稿（編集・取り消しの対象）で、なければ空にする。
    `choices`は最新のエージェントの問いの選択肢とし、`reason`はその問いの尋ねる理由の1行とする。
    pyfltr: allow-comment
    """
    if not uwi_thread.is_thread(body):
        return None
    thread = uwi_thread.parse_or_none(body)
    if thread is None:
        return {"thread": True, "thread_broken": True, "answer": None, "answer_editable": False, "choices": []}
    latest = thread.latest_question_index()
    question = thread.posts[latest] if latest is not None else None
    editable = None if closed else thread.editable_user_post()
    return {
        "thread": True,
        "thread_broken": False,
        "body_html": render_html(thread, render_markdown, closed=closed),
        "answer": editable.body if editable is not None else None,
        "answer_editable": editable is not None,
        "awaiting_answer": thread.awaiting_answer(),
        "choices": [choice.label for choice in question.choices] if question is not None else [],
        "question_reason": reason_text(question.reason) if question is not None and question.reason else None,
        "posts": [post.as_dict() for post in thread.posts],
    }
