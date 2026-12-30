import re
import typing
from collections.abc import Mapping

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import partial_record as _partial_record
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.constants import REPORT_TITLE_PREFIX
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import markdown_headings as _markdown_headings
from agent_toolkit._common.frontmatter import normalize_newlines
from agent_toolkit._common.rejection import Check

ANSWER_MARKER = "<!-- ユーザーはこの行以降に回答を追記する -->"


class ApprovalParts(typing.NamedTuple):
    question: str
    answer: str
    choices: list[str] | None


def approval_parts(body: str) -> ApprovalParts | None:
    if _uwi_thread.is_thread(body):
        thread = _uwi_thread.parse_or_none(body)
        approval = thread.approval() if thread is not None else None
        if approval is None:
            return None
        question, answer = approval
        return ApprovalParts(
            question.approval_text(), answer.body if answer is not None else "", [choice.label for choice in question.choices]
        )
    if ANSWER_MARKER not in body:
        return None
    question_text, answer_text = body.rsplit(ANSWER_MARKER, 1)
    return ApprovalParts(question_text, answer_text, None)


QUESTION_HEADING = "## 質問"

ANSWER_HEADING = "## 回答"
PROGRESS_HEADING = "## 経過"


def append_progress(previous: str, message: str, *, filename: str) -> tuple[str, str]:
    if _uwi_thread.is_thread(_uwi_thread.body_of(previous)):
        if _partial_record.is_record(message):
            return _uwi_thread.add_record(previous, message)
        raise WebInputError(
            Check.MISTAKE.explain(f"UWIのやりとりには追記できない: {filename}"),
            next_action=(
                f"ユーザーへの返事なら`atk wi show {filename}`で最後の投稿を読み、"
                f"`atk wi reply {filename} --body-file <原稿>`で投稿する。作業の記録なら、元のAWIへ追記する"
            ),
        )

    def headings(text: str) -> list[tuple[int, str]]:
        return [
            (token.map[0], name.strip())
            for token, name in _markdown_headings.top_level_atx_headings(text, 2)
            if token.map is not None
        ]

    if (
        not message.strip()
        or ANSWER_MARKER in message
        or any(line.strip() == "---" for line in message.splitlines())
        or any(token.level == 0 for depth in (1, 2) for token, _ in _markdown_headings.parse_headings(message, depth))
    ):
        raise WebInputError(
            Check.MISTAKE.explain("UWIの経過に質問・回答・別の節は指定できません"), next_action="追記する経過本文だけを指定する"
        )

    sections = headings(previous)
    names = [name for _, name in sections]
    question, answer, progress = (value.removeprefix("## ") for value in (QUESTION_HEADING, ANSWER_HEADING, PROGRESS_HEADING))
    malformed = WebInputError("UWIの質問・経過・回答の位置を確定できません", next_action="保存済みUWIを確認する")
    if names.count(question) != 1 or names.count(answer) != 1 or names.count(progress) > 1:
        raise malformed
    end = names.index(answer)
    if names.index(question) >= end or (progress in names and not names.index(question) < names.index(progress) < end):
        raise malformed

    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|$)", previous)
    answer_stop = sections[end + 1][0] if end + 1 < len(sections) else len(lines)
    if not any(line.strip() == ANSWER_MARKER for line in lines[sections[end][0] + 1 : answer_stop]):
        raise malformed
    existing = progress in names
    position = sections[names.index(progress) + 1 if existing else end][0]
    before, after = "".join(lines[:position]), "".join(lines[position:])
    newline = "\r\n" if before.endswith("\r\n") else "\n"
    body = normalize_newlines(message).strip("\n").replace("\n", newline)
    heading = "" if existing else PROGRESS_HEADING + newline * 2
    separator = "" if before.endswith(newline * 2) else newline
    insertion = separator + heading + body + newline * 2
    updated = before + insertion + after
    expected = names if existing else [*names[:end], progress, *names[end:]]
    if [name for _, name in headings(updated)] != expected:
        raise WebInputError(
            Check.MISTAKE.explain("UWIの経過を追記すると既存の節が変わります"),
            next_action="経過のコードブロックなどを閉じて指定する",
        )
    return updated, insertion


_SENTENCE_BOUNDARY = re.compile(r"(?<=[。．.!！])|\n")
_TRAILING_QUESTION = re.compile(r"か[。．]?(?:[（(][^（）()]*[）)])?[」』）)]*[。．]?$")


def _looks_like_question(message: str) -> bool:
    """規定の位置や対象の種類を変える改訂では、本関数と`warn_question_quality`も同じ変更単位で直す。
    pyfltr: allow-comment(連動先)
    """
    lead = re.split(r"^## ", message, maxsplit=1, flags=re.MULTILINE)[0]
    for sentence in _SENTENCE_BOUNDARY.split(lead):
        stripped = sentence.strip()
        if "？" in stripped or "?" in stripped or _TRAILING_QUESTION.search(stripped):
            return True
    return False


def _detect_self_containment_deficiency(message: str) -> str | None:

    identifier_pattern = re.compile(r"(?<![0-9A-Za-z])(?:fb|Q|FB)\s?\d{2,}(?![0-9A-Za-z])")
    context_words = (
        "のため",
        "という",
        "について",
        "背景",
        "経緯",
        "対象",
        "実装",
        "反映",
        "採否",
        "判定",
    )
    match = identifier_pattern.search(message)
    if match is not None:
        window_start = max(0, match.start() - 30)
        window_end = min(len(message), match.end() + 30)
        surrounding = message[window_start:window_end]
        if not any(word in surrounding for word in context_words):
            return "一時識別子の単独使用"
    return None


def strip_unanswered_uwi_wrapper(body: str) -> str:
    newline_without_crlf_split = r"(?:\r\n|\r(?!\n)|\n)"
    blank = rf"(?:{newline_without_crlf_split}[^\S\r\n]*)"
    leading = re.match(
        rf"\A(?:[^\S\r\n]*{newline_without_crlf_split})*{re.escape(QUESTION_HEADING)}(?:{newline_without_crlf_split}|\Z)"
        rf"(?:[^\S\r\n]*{newline_without_crlf_split})*",
        body,
    )
    if leading is not None:
        body = body[leading.end() :]
    trailing = re.search(
        rf"(?:\A|(?<=[\r\n])){re.escape(ANSWER_HEADING)}{blank}*"
        rf"(?:{newline_without_crlf_split}{re.escape(ANSWER_MARKER)}{blank}*)?\Z",
        body,
    )
    if trailing is not None:
        body = body[: trailing.start()].rstrip("\r\n")
    return body


_WORK_REPORT_TITLE = re.compile(r"報告[:：]")


def is_work_report(body: str, *, question_type: object, metadata: Mapping[str, object]) -> bool:
    if question_type not in ("post-approval", "report"):
        return False
    if metadata.get("run_skill_report") == "true":
        return True
    titles = _markdown_headings.top_level_atx_headings(_markdown_headings.without_literal_blocks(body), 1)
    return bool(titles) and _WORK_REPORT_TITLE.match(titles[0][1].strip()) is not None


def with_report_title(body: str, *, metadata: Mapping[str, object]) -> str:
    if is_work_report(body, question_type="post-approval", metadata=metadata):
        return body
    title, rest = _uwi_thread.split_title(body)
    return f"{REPORT_TITLE_PREFIX}{title}\n\n{rest}\n"


def is_report_entry(body: str, *, question_type: object, metadata: Mapping[str, object]) -> bool:
    return question_type == "report" or is_work_report(body, question_type=question_type, metadata=metadata)


def question_opening(body: str) -> str:
    body = strip_unanswered_uwi_wrapper(body)
    end = next(
        (token.map[0] for token, _name in _markdown_headings.parse_headings(body, 2) if token.level == 0 and token.map),
        None,
    )
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|$)", body)
    start = next(
        (token.map[0] for token, _name in _markdown_headings.parse_headings(body, 1) if token.level == 0 and token.map),
        0,
    )
    if (end is not None and start >= end) or any(line.strip() for line in lines[:start]):
        start = 0
    return "".join(lines[start:end])


def warn_question_quality(filename: str, message: str) -> None:
    thread = _uwi_thread.parse_or_none(message)
    if thread is not None:
        question = thread.posts[0].question or ""
        lead = question
        message = question + "\n" + thread.posts[0].body
    else:
        lead = message
    if not _looks_like_question(lead):
        _outcome.report_warning(
            f"{filename}の問いが疑問文になっていない。",
            next_action=(
                "回答者が何に答えるべきか分かる疑問文を問い（question）に書く。"
                f"直す場合は`atk wi reply {filename} --question-file <JSON>`で問い直す"
            ),
        )
    reason = _detect_self_containment_deficiency(message)
    if reason is not None:
        _outcome.report_warning(
            f"{filename}の質問本文が単独で判断可能な情報を欠く可能性がある（{reason}）。",
            next_action=(
                "`agent-toolkit:draft-wi/references/draft-uwi.md`「載せる情報」に沿って、本文だけで対象が分かる形に見直す。"
                f"直す場合は`atk wi reply {filename} --question-file <JSON>`で問い直す"
            ),
        )
