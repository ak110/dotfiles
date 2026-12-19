import re
import typing
from collections.abc import Mapping

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import markdown_headings as _markdown_headings
from agent_toolkit._common.rejection import Check

ANSWER_MARKER = "<!-- ユーザーはこの行以降に回答を追記する -->"
"""UWIエントリの回答欄開始位置を示すHTMLコメント。  pyfltr: allow-comment

`add.add_entries`が投入時に付与し、`answer_uwi`・`cmd_answer`が回答本文の切り出しに使う。
本文字列を直接記述せず、常に本定数を参照する。
"""


class ApprovalParts(typing.NamedTuple):
    question: str
    answer: str
    choices: list[str] | None
    """問いの選択肢。旧形式は`None`で、frontmatterの`choices`を使う。  pyfltr: allow-comment"""


def approval_parts(body: str) -> ApprovalParts | None:
    """承認の照合に使う問いと回答を返す。読めない本文は`None`を返す。

    旧形式は回答欄の標識の前後、スレッド形式は直近のエージェントの問いと、その後の最新のユーザー投稿とする。
    エージェントの投稿と、聞き直しより前のユーザーの投稿は承認に使わない。
    pyfltr: allow-comment
    """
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

_RESERVED_MARKUP_HEADINGS = (QUESTION_HEADING, ANSWER_HEADING)


def append_progress(previous: str, message: str) -> tuple[str, str]:
    """UWIへエージェントの経過を足す。スレッド形式では返事の投稿として足す。  pyfltr: allow-comment"""
    if _uwi_thread.is_thread(_uwi_thread.body_of(previous)):
        return _uwi_thread.add_agent_post(previous, _uwi_thread.agent_post(message, kind=_uwi_thread.KIND_REPLY))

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
    body = _markdown_headings.normalize_newlines(message).strip("\n").replace("\n", newline)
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
    """UWIの質問本文の冒頭に問い（疑問文）があるかを簡易判定する。  pyfltr: allow-comment

    判定条件の定義元は`agent-toolkit:draft-wi/references/draft-uwi.md`「構成」であり、同節は問い（`question`）を疑問文にすると定める。
    スレッド形式では呼び出し側が問いだけを渡す。旧形式（末尾に`## 判断材料`を置いた本文）を渡した時に背景を問いと
    取り違えないよう、最初の行頭`## `より前（見出しがなければ全体）だけを判定範囲とし、範囲内に`？`・`?`を含む文、
    または「か」で終わる文（後ろに句点、閉じ括弧、括弧書きの補足が続く場合を含む）が1つ以上あれば問いとみなす。
    規定の位置や対象の種類を変える改訂では、本関数と`warn_question_quality`も同じ変更単位で直す。
    高度な自然言語処理は導入せず、誤検知は許容してユーザーが目視で気づける警告にとどめる。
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
    """作業完了の報告（事後承認型で、表題が`# 報告:`か、生成コードが`run_skill_report: true`を明示したもの）かを返す。

    報告は回答の形式と分けて保存前に判定し、質問の根拠・保存先・振り返りの引き継ぎの検査に使う。  pyfltr: allow-comment
    """
    if question_type != "post-approval":
        return False
    if metadata.get("run_skill_report") == "true":
        return True
    titles = _markdown_headings.top_level_atx_headings(_markdown_headings.without_literal_blocks(body), 1)
    return bool(titles) and _WORK_REPORT_TITLE.match(titles[0][1].strip()) is not None


def is_report_entry(body: str, *, question_type: object, metadata: Mapping[str, object]) -> bool:
    """回答なしの報告（`report`）か作業完了の報告かを返す。  pyfltr: allow-comment"""
    return question_type == "report" or is_work_report(body, question_type=question_type, metadata=metadata)


def require_question_grounds(
    message: str, *, source: object, question_type: object, metadata: Mapping[str, object] | None = None
) -> None:
    """由来のある質問に、ユーザー固有の点、代われない理由、確かめ方があることを確かめる。  pyfltr: allow-comment

    起草者が規範を読まずに保存しても、状態を尋ねる問いに確認手順を書く要件がこの拒否で届く（2026-12-08、
    手順のないUWIにユーザーが「確認手順も書いて。ユーザーに無駄に考えさせないで。」と回答した）。
    """
    if (
        not isinstance(source, str)
        or not source.strip()
        or is_report_entry(message, question_type=question_type, metadata=metadata or {})
    ):
        return
    prose = _markdown_headings.without_literal_blocks(message)
    material = _markdown_headings.last_h2_section_lines(prose, "判断材料") or []
    fields = [line.strip().removeprefix("- ") for line in material]
    missing = []
    for label in ("ユーザーにしか決められない点", "エージェントが代われない理由", "確かめ方"):
        prefix = f"{label}:"
        if not any(line.startswith(prefix) and line[len(prefix) :].strip() for line in fields):
            missing.append(prefix)
    if missing:
        raise WebInputError(
            Check.MISTAKE.explain("判断材料に値がある行が必要です: " + "、".join(missing)),
            next_action=(
                "agent-toolkit:confirm-with-userの「確認要否の判定」で根拠を確かめて3行を書く。書けなければUWIにせず判断と結果を報告する。"
                "`確かめ方:`は、ユーザーが環境の状態を確かめて答える問いなら環境ごとにそのまま貼り付けて実行できるコマンドと各選択肢に当たる出力を、"
                "状態を確かめずに答えられる問い（選好・判断・認可）なら`確かめ方: 不要（<理由>）`と書く"
                "（基準は`agent-toolkit:draft-wi/references/draft-uwi.md`「ユーザーへ操作を依頼する場合」）"
            ),
        )
    reasons = [line.partition(":")[2].strip() for line in fields if line.startswith("エージェントが代われない理由:")]
    if len(reasons) != 1 or not re.fullmatch(r"\[出所: (?:なし|ユーザー要件: [^\s\]][^\]]*)\]\s*\S.*", reasons[0]):
        raise WebInputError(
            Check.MISTAKE.explain("エージェントが代われない理由の出所と説明が必要です。"),
            next_action=(
                "確定した事実と採用済みWIを調べ、既決なら適用し、技術案の了承や担当が補った完成条件は自分で見直してください。"
                "ユーザーの目的・外部仕様・選好・認可を変えるなら「[出所: ユーザー要件: 出典と変更点]」、"
                "過去の判断によらない問いなら「[出所: なし]」を理由の先頭に付けてください"
            ),
        )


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


def reject_reserved_uwi_markup(body: str) -> None:
    violations: list[str] = []
    if ANSWER_MARKER in body:
        violations.append("回答欄マーカー")
    for line in body.splitlines():
        if line.strip() in _RESERVED_MARKUP_HEADINGS:
            violations.append(f"見出し（{line.strip()}）")
    if violations:
        raise WebInputError(
            Check.MISTAKE.explain(f"UWI本文にツールが自動付与する要素が含まれています: {', '.join(violations)}"),
            next_action="本文には質問内容のみを書いてください",
        )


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
