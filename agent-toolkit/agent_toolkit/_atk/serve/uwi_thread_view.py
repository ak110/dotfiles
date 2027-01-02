from __future__ import annotations

import html
import re
from collections.abc import Callable

from agent_toolkit._atk.wi import partial_record, user_text, uwi_thread
from agent_toolkit._common import display_time

type _RenderMarkdown = Callable[[str, tuple[user_text.WrittenLines, ...]], str]

_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_SOURCE_MARK = re.compile(r"^\[出所: なし\]\s*")

_AUTHOR_LABELS = {uwi_thread.AUTHOR_AGENT: "エージェント", uwi_thread.AUTHOR_USER: "あなた"}

LATEST_POST_ID = "uwi-latest-post"


def _inline(text: str) -> str:
    return _CODE.sub(lambda match: f"<code>{match[2].strip()}</code>", html.escape(text))


def reason_text(reason: str) -> str:
    return _SOURCE_MARK.sub("", reason.strip())


def verification_shown(verification: str | None) -> bool:
    return bool(verification and verification.strip() and not verification.strip().startswith("不要"))


def render_html(thread: uwi_thread.Thread, render_markdown: _RenderMarkdown, *, closed: bool = False) -> str:
    current = thread.latest_question_index() if thread.awaiting_answer() and not closed else None
    agent_indexes = [index for index, post in enumerate(thread.posts) if post.is_agent]
    latest_agent = agent_indexes[-1] if len(thread.posts) >= 2 and agent_indexes else None
    title = thread.shown_title()
    parts = [f"<h1>{_inline(title)}</h1>", '<ol class="uwi-thread" aria-label="やりとり">']
    for index, post in enumerate(thread.posts):
        author = _AUTHOR_LABELS.get(post.author, post.author)
        moment = display_time.format_display_iso(post.at)
        classes = f"uwi-post uwi-post-{html.escape(post.author)} uwi-post-kind-{html.escape(post.kind)}"
        anchor = f' id="{LATEST_POST_ID}" tabindex="-1"' if index == latest_agent else ""
        parts.append(f'<li class="{classes}" data-post-id="{html.escape(post.id)}"{anchor}>')
        parts.append(
            '<p class="uwi-post-header">'
            f'<span class="uwi-post-author">{html.escape(author)}</span>'
            f'<time datetime="{html.escape(post.at)}">{html.escape(moment)}</time>'
            "</p>"
        )
        lines = [thread.title] if index == 0 and title != thread.title else []
        if post.kind == uwi_thread.KIND_QUESTION and post.question and (index > 0 or post.question != thread.title):
            lines.append(post.question)
        parts.extend(f'<p class="uwi-post-question-text">{_inline(line)}</p>' for line in lines)
        if post.body.strip():
            parts.append(f'<div class="uwi-post-body">{render_markdown(post.body, user_text.post_lines(post))}</div>')
        described = any(choice.description for choice in post.choices)
        if post.kind == uwi_thread.KIND_QUESTION and post.choices and (index != current or described):
            if index != current:
                parts.append('<details class="uwi-post-past-choices"><summary>選択肢</summary>')
            parts.append('<ul class="uwi-post-choices" aria-label="選択肢">')
            for choice in post.choices:
                description = (
                    f'<span class="uwi-choice-description">{_inline(choice.description)}</span>' if choice.description else ""
                )
                parts.append(f'<li><span class="uwi-choice-label">{html.escape(choice.label)}</span>{description}</li>')
            parts.append("</ul>" if index == current else "</ul></details>")
        if post.kind == uwi_thread.KIND_QUESTION:
            if post.reason and post.reason.strip():
                parts.append(f'<p class="uwi-post-reason"><span>尋ねる理由: </span>{_inline(reason_text(post.reason))}</p>')
            if verification_shown(post.verification):
                parts.append(
                    f'<div class="uwi-post-verification"><p>確かめ方:</p>{render_markdown(post.verification or "", ())}</div>'
                )
        parts.append("</li>")
    parts.append("</ol>")
    if closed and thread.posts and not thread.posts[-1].is_agent:
        tail = partial_record.without_records(thread.tail)
        parts.append(render_markdown(tail, user_text.written_lines(tail)))
    return "".join(parts)


def detail_fields(body: str, render_markdown: _RenderMarkdown, *, closed: bool = False) -> dict[str, object] | None:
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
        "posts": [post.as_dict() for post in thread.posts],
    }
