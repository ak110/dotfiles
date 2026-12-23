"""UWIを投稿の並び（スレッド）として保存・解析し、回答待ち・未処理のユーザー投稿・承認の対象を判定する。

新しく作るUWIの本文は、表題（H1）、投稿の並び、スレッドの終わりの標識の順に置く。
各投稿は、投稿者・種類・時刻などをJSONで持つHTMLコメントの標識の行から、次の標識の行までである。
ユーザーの投稿も見出しや区切り線を含みうるため、投稿の境界は標識の行だけで決める。
採否の`## 処理結果`は終わりの標識の後ろに付くため、投稿の本文に混ざらない。

旧形式（`## 質問`・`## 回答`と回答欄の標識）のUWIはこの形式に当たらず、呼び出し側が旧来の経路で読む。
標識はあるのに解析できない本文は、回答待ちとして扱い、承認にも未処理のユーザー投稿にも数えない。
pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import re
import uuid
from collections.abc import Mapping, Sequence

from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import display_time
from agent_toolkit._common.rejection import Check

POST_MARKER_PREFIX = "<!-- atk-uwi-post "
"""投稿の始まりを示す標識の行の接頭辞。続くJSONと` -->`で1行を成す。  pyfltr: allow-comment"""

THREAD_END_MARKER = "<!-- atk-uwi-thread-end -->"
"""投稿の並びの終わりを示す標識の行。採否の`## 処理結果`はこの行の後ろに付く。  pyfltr: allow-comment"""

AUTHOR_AGENT = "agent"
AUTHOR_USER = "user"

KIND_QUESTION = "question"
"""エージェントの問い。選択肢を2つ以上持ち、ユーザーの投稿があるまで回答待ちになる。  pyfltr: allow-comment"""

KIND_REPLY = "reply"
"""エージェントの返事。選択肢を持たない文章で、回答待ちを解消も開始もしない。  pyfltr: allow-comment"""

KIND_CLOSING = "closing"
"""UWIを閉じる（採用・却下）ときのエージェントの最後の一言。  pyfltr: allow-comment"""

KIND_REPORT = "report"
"""報告の1件目の投稿。問いを持たない。  pyfltr: allow-comment"""

KIND_ANSWER = "answer"
"""ユーザーの投稿。  pyfltr: allow-comment"""

AGENT_KINDS = (KIND_QUESTION, KIND_REPLY, KIND_CLOSING, KIND_REPORT)

POST_APPROVAL_QUESTION = "この対応で問題ありませんか？"
"""事後承認の固定の問い。選択肢は`constants.POST_APPROVAL_CHOICES`に固定する。  pyfltr: allow-comment"""

YES_NO_CHOICES = ("はい", "いいえ")

_USER_KINDS = ((AUTHOR_USER, KIND_ANSWER), (AUTHOR_USER, KIND_QUESTION))
"""ユーザーの投稿の種類。問いはユーザー自身が作った質問の1件目にだけ置ける。  pyfltr: allow-comment"""

_SOURCE_MARK = re.compile(r"\[出所: (?:なし|ユーザー要件: [^\s\]][^\]]*)\]\s*\S.*", re.DOTALL)

_RESERVED_LINE = re.compile(r"^\s*(?:<!--\s*atk-uwi-|<!-- ユーザーはこの行以降に回答を追記する -->)", re.MULTILINE)


@dataclasses.dataclass(frozen=True)
class Choice:
    label: str
    description: str = ""


@dataclasses.dataclass(frozen=True)
class Post:
    id: str
    author: str
    kind: str
    at: str
    body: str = ""
    question: str | None = None
    choices: tuple[Choice, ...] = ()
    reason: str | None = None
    verification: str | None = None

    @property
    def is_agent(self) -> bool:
        return self.author == AUTHOR_AGENT

    @property
    def is_user(self) -> bool:
        """ユーザーの回答・返信か。ユーザー自身が作った質問の1件目は含めず、問いとして判定する。  pyfltr: allow-comment"""
        return self.author == AUTHOR_USER and self.kind == KIND_ANSWER

    def marker(self) -> str:
        fields: dict[str, object] = {"id": self.id, "author": self.author, "kind": self.kind, "at": self.at}
        if self.question is not None:
            fields["question"] = self.question
        if self.choices:
            fields["choices"] = [{"label": choice.label, "description": choice.description} for choice in self.choices]
        if self.reason is not None:
            fields["reason"] = self.reason
        if self.verification is not None:
            fields["verification"] = self.verification
        encoded = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
        # `-->`でコメントが閉じないよう、JSONの文字列の中の`>`と`<`を逃がす。  pyfltr: allow-comment
        return POST_MARKER_PREFIX + encoded.replace("<", "\\u003c").replace(">", "\\u003e") + " -->"

    def approval_text(self) -> str:
        """承認の照合に使う、問いの投稿の内容を一意に表す文字列。  pyfltr: allow-comment"""
        lines = [self.question or ""]
        lines.extend(f"- {choice.label}: {choice.description}" for choice in self.choices)
        if self.reason is not None:
            lines.append(f"尋ねる理由: {self.reason}")
        if self.verification is not None:
            lines.append(f"確かめ方: {self.verification}")
        return "\n".join(lines) + "\n\n" + self.body

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "author": self.author,
            "kind": self.kind,
            "at": self.at,
            "body": self.body,
            "question": self.question,
            "choices": [{"label": choice.label, "description": choice.description} for choice in self.choices],
            "reason": self.reason,
            "verification": self.verification,
        }


@dataclasses.dataclass(frozen=True)
class Thread:
    title: str
    posts: tuple[Post, ...]
    tail: str = ""
    """終わりの標識より後ろの本文（`## 処理結果`など）。  pyfltr: allow-comment"""

    def latest_question_index(self) -> int | None:
        return next((index for index in range(len(self.posts) - 1, -1, -1) if self.posts[index].kind == KIND_QUESTION), None)

    def last_agent_index(self) -> int | None:
        return next((index for index in range(len(self.posts) - 1, -1, -1) if self.posts[index].is_agent), None)

    def awaiting_answer(self) -> bool:
        """最新のエージェントの問いの後に、ユーザーの投稿がない。  pyfltr: allow-comment"""
        index = self.latest_question_index()
        return index is not None and not any(post.is_user for post in self.posts[index + 1 :])

    def answered(self) -> bool:
        """回答待ちでなく、ユーザーの投稿が1件以上ある（報告への返信を含む）。  pyfltr: allow-comment"""
        return not self.awaiting_answer() and any(post.is_user for post in self.posts)

    def pending_user_posts(self) -> tuple[Post, ...]:
        """最後のエージェントの投稿より後のユーザーの投稿（未処理のユーザー投稿）。  pyfltr: allow-comment"""
        index = self.last_agent_index()
        return tuple(post for post in self.posts[(-1 if index is None else index) + 1 :] if post.is_user)

    def has_user_post(self) -> bool:
        return any(post.is_user for post in self.posts)

    def approval(self) -> tuple[Post, Post | None] | None:
        """承認の照合に使う、直近の問いと、その後の最新のユーザー投稿を返す。問いがなければ`None`。  pyfltr: allow-comment"""
        index = self.latest_question_index()
        if index is None:
            return None
        users = [post for post in self.posts[index + 1 :] if post.is_user]
        return self.posts[index], users[-1] if users else None

    def editable_user_post(self) -> Post | None:
        """次のエージェントの投稿が来るまで編集・取り消しできる、最新のユーザー投稿。  pyfltr: allow-comment"""
        return self.posts[-1] if self.posts and self.posts[-1].is_user else None

    def own_question_editable(self) -> bool:
        """ユーザー自身が作った質問で、エージェントの投稿がまだなく、1件目を直せる。  pyfltr: allow-comment"""
        first = self.posts[0] if self.posts else None
        return (
            first is not None
            and (first.author, first.kind) == (AUTHOR_USER, KIND_QUESTION)
            and not any(post.is_agent for post in self.posts)
        )

    def notifiable_agent_posts(self) -> tuple[Post, ...]:
        """現在ユーザーの回答を待つ、エージェントからの最新の問いを返す。  pyfltr: allow-comment"""
        index = self.latest_question_index()
        if index is None or not self.posts[index].is_agent or not self.awaiting_answer():
            return ()
        return (self.posts[index],)

    def render(self) -> str:
        parts = [f"\n# {self.title}\n"]
        for post in self.posts:
            parts.append(f"\n{post.marker()}\n")
            if post.body.strip():
                parts.append(f"\n{post.body.strip()}\n")
        parts.append(f"\n{THREAD_END_MARKER}\n")
        if self.tail.strip():
            parts.append("\n" + self.tail.strip("\n") + "\n")
        return "".join(parts)

    def with_posts(self, posts: Sequence[Post]) -> Thread:
        return dataclasses.replace(self, posts=tuple(posts))


class ThreadFormatError(ValueError):
    pass


def is_thread(body: str) -> bool:
    """本文がスレッド形式の標識を持つかを返す（解析できるかは問わない）。  pyfltr: allow-comment"""
    return any(line.rstrip() == THREAD_END_MARKER or line.startswith(POST_MARKER_PREFIX) for line in body.splitlines())


def _decode_post(line: str, body: str) -> Post:
    raw = line.strip().removeprefix(POST_MARKER_PREFIX).removesuffix("-->").strip()
    try:
        fields = json.loads(raw)
    except ValueError as error:
        raise ThreadFormatError(f"投稿の標識のJSONを読めない: {error}") from error
    if not isinstance(fields, dict):
        raise ThreadFormatError("投稿の標識がJSONオブジェクトでない")
    strings = {key: fields.get(key) for key in ("id", "author", "kind", "at")}
    if any(not isinstance(value, str) or not value for value in strings.values()):
        raise ThreadFormatError("投稿の標識にid・author・kind・atがない")
    author, kind = strings["author"], strings["kind"]
    if (author, kind in AGENT_KINDS) != (AUTHOR_AGENT, True) and (author, kind) not in _USER_KINDS:
        raise ThreadFormatError(f"投稿者と種類の組が不正: {author}/{kind}")
    raw_choices = fields.get("choices", [])
    if not isinstance(raw_choices, list):
        raise ThreadFormatError("choicesが配列でない")
    choices = []
    for item in raw_choices:
        if not isinstance(item, dict) or not isinstance(item.get("label"), str) or not item["label"].strip():
            raise ThreadFormatError("選択肢の形式が不正")
        description = item.get("description", "")
        choices.append(Choice(item["label"], description if isinstance(description, str) else ""))
    optional = {}
    for key in ("question", "reason", "verification"):
        value = fields.get(key)
        if value is not None and not isinstance(value, str):
            raise ThreadFormatError(f"{key}が文字列でない")
        optional[key] = value
    if kind == KIND_QUESTION and (not optional["question"] or len(choices) < 1):
        raise ThreadFormatError("問いの投稿に問いか選択肢がない")
    return Post(
        id=str(strings["id"]),
        author=str(author),
        kind=str(kind),
        at=str(strings["at"]),
        body=body.strip("\n"),
        question=optional["question"],
        choices=tuple(choices),
        reason=optional["reason"],
        verification=optional["verification"],
    )


def parse(body: str) -> Thread:
    """スレッド形式の本文を解析する。形式に合わなければ`ThreadFormatError`を送出する。  pyfltr: allow-comment"""
    lines = body.replace("\r\n", "\n").split("\n")
    ends = [index for index, line in enumerate(lines) if line.rstrip() == THREAD_END_MARKER]
    if len(ends) != 1:
        raise ThreadFormatError("スレッドの終わりの標識が1つでない")
    end = ends[0]
    starts = [index for index, line in enumerate(lines[:end]) if line.startswith(POST_MARKER_PREFIX)]
    if not starts or any(line.startswith(POST_MARKER_PREFIX) for line in lines[end + 1 :]):
        raise ThreadFormatError("投稿の標識が終わりの標識の前にない")
    head = [line for line in lines[: starts[0]] if line.strip()]
    if len(head) != 1 or not head[0].startswith("# "):
        raise ThreadFormatError("表題（H1）の行が投稿の前に1行ない")
    posts = []
    for position, start in enumerate(starts):
        stop = starts[position + 1] if position + 1 < len(starts) else end
        posts.append(_decode_post(lines[start], "\n".join(lines[start + 1 : stop])))
    ids = [post.id for post in posts]
    if len(set(ids)) != len(ids):
        raise ThreadFormatError("投稿のidが重複している")
    if posts[0].kind not in (KIND_QUESTION, KIND_REPORT) or (posts[0].author, posts[0].kind) == (AUTHOR_USER, KIND_REPORT):
        raise ThreadFormatError("1件目の投稿が問いか報告でない")
    if any((post.author, post.kind) == (AUTHOR_USER, KIND_QUESTION) for post in posts[1:]):
        raise ThreadFormatError("ユーザーの問いは1件目にだけ置ける")
    return Thread(title=head[0].removeprefix("# ").strip(), posts=tuple(posts), tail="\n".join(lines[end + 1 :]))


def stable_text(body: str) -> str:
    """投稿の標識から、作るたびに変わるidと時刻を除いた本文を返す（同じ原稿の照合に使う）。

    旧形式と読めない標識はそのまま返す。
    pyfltr: allow-comment
    """
    if not is_thread(body):
        return body
    lines = []
    for line in body.split("\n"):
        if line.startswith(POST_MARKER_PREFIX):
            with contextlib.suppress(ThreadFormatError):
                line = dataclasses.replace(_decode_post(line, ""), id="", at="").marker()
        lines.append(line)
    return "\n".join(lines)


def first_user_post_line(body: str) -> int | None:
    """解析できるスレッドの最初のユーザー投稿の標識の行番号（本文の1始まり）を返す。なければ`None`。  pyfltr: allow-comment"""
    if parse_or_none(body) is None:
        return None
    for index, line in enumerate(body.replace("\r\n", "\n").split("\n")):
        if line.startswith(POST_MARKER_PREFIX) and _decode_post(line, "").is_user:
            return index + 1
    return None


def parse_or_none(body: str) -> Thread | None:
    """スレッド形式なら解析結果を、旧形式か解析できなければ`None`を返す。  pyfltr: allow-comment"""
    if not is_thread(body):
        return None
    try:
        return parse(body)
    except ThreadFormatError:
        return None


def readable(thread: Thread) -> str:
    """スレッドを、表題と投稿ごとの見出しを付けた読みやすいMarkdownにする（原稿の確認と表示に使う）。  pyfltr: allow-comment"""
    lines = [f"# {thread.title}", ""]
    for post in thread.posts:
        lines.append(f"- 投稿: {post.author}/{post.kind}（{display_time.format_display_iso(post.at, seconds=True)}）")
        if post.kind == KIND_QUESTION:
            lines.append(f"- 問い: {post.question}")
            lines.extend(
                f"- 選択肢: {choice.label}" + (f"（{choice.description}）" if choice.description else "")
                for choice in post.choices
            )
            if post.reason is not None:
                lines.append(f"- 尋ねる理由: {post.reason}")
            if post.verification is not None:
                lines.append(f"- 確かめ方: {post.verification}")
        lines.append("")
        if post.body.strip():
            lines.extend([post.body.strip(), ""])
    return "\n".join(lines)


def first_post_document(thread: Thread) -> str:
    """表題と1件目の投稿の本文を、見出し付きのMarkdownにして返す（AWIへの転記などに使う）。  pyfltr: allow-comment"""
    return f"# {thread.title}\n\n{thread.posts[0].body.strip()}\n"


def body_of(text: str) -> str:
    """WIファイルの全文からfrontmatterを除いた本文を返す。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi.frontmatter import parse_frontmatter

    parsed = parse_frontmatter(text)
    return parsed[1] if parsed is not None else text


def now_iso(now: datetime.datetime | None = None) -> str:
    return (now or datetime.datetime.now()).astimezone().isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def reject_reserved_markup(text: str, *, what: str) -> None:
    """投稿の本文に、投稿の境界と回答欄の標識を置かせない。  pyfltr: allow-comment"""
    if _RESERVED_LINE.search(text) is not None:
        raise WebInputError(
            Check.MISTAKE.explain(f"{what}に`atk`が使う標識（<!-- atk-uwi- で始まる行か回答欄の標識）が含まれています"),
            next_action="標識の行を除いて指定し直す",
        )


def _required_text(data: Mapping[str, object], key: str, label: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise WebInputError(
            Check.MISTAKE.explain(f"質問の入力に{label}（{key}）がありません"), next_action=f"{key}へ{label}を書いて指定し直す"
        )
    return value.strip()


def parse_choices(raw: object) -> tuple[Choice, ...]:
    if not isinstance(raw, list):
        raise WebInputError(
            Check.MISTAKE.explain("質問の入力のchoicesは配列で指定してください"),
            next_action='choicesへ[{"label": "短い名前", "description": "選んだ結果"}, ...]を2件以上指定する',
        )
    choices = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            choices.append(Choice(item.strip()))
            continue
        if not isinstance(item, dict) or not isinstance(item.get("label"), str) or not item["label"].strip():
            raise WebInputError(
                Check.MISTAKE.explain("選択肢には空でないlabelが必要です"),
                next_action='各選択肢を{"label": "短い名前", "description": "選んだ結果"}で書く',
            )
        description = item.get("description", "")
        if not isinstance(description, str):
            raise WebInputError(
                Check.MISTAKE.explain("選択肢のdescriptionは文字列で指定してください"), next_action="descriptionを文字列にする"
            )
        if set(item) - {"label", "description"}:
            raise WebInputError(
                Check.MISTAKE.explain(
                    "選択肢に使えないキーがあります: " + "、".join(sorted(set(item) - {"label", "description"}))
                ),
                next_action="選択肢はlabelとdescriptionだけで書く",
            )
        choices.append(Choice(item["label"].strip(), description.strip()))
    labels = [choice.label for choice in choices]
    if len(set(labels)) != len(labels):
        raise WebInputError(
            Check.MISTAKE.explain("選択肢のlabelが重複しています"), next_action="選択肢ごとに異なるlabelを付ける"
        )
    return tuple(choices)


QUESTION_KEYS = frozenset(("question", "choices", "reason", "verification", "body", "title", "frontmatter", "question_type"))


@dataclasses.dataclass(frozen=True)
class QuestionInput:
    """AskUserQuestionの1問と同じ形の質問の入力。  pyfltr: allow-comment"""

    question: str
    choices: tuple[Choice, ...]
    reason: str | None
    verification: str | None
    body: str = ""
    title: str | None = None


def question_input_from_json(
    text: str, *, source_name: str = "質問の入力"
) -> tuple[QuestionInput, dict[str, object], str | None]:
    """質問の入力（JSON）を読み、入力・frontmatterの追加の値・回答形式を返す。

    検査のうち出所と確かめ方の要否は保存時（`validate_question`）が行う。
    pyfltr: allow-comment
    """
    try:
        fields = json.loads(text)
    except ValueError as error:
        raise WebInputError(
            Check.MISTAKE.explain(f"{source_name}をJSONとして読めません: {error}"), next_action="JSONの構文を直して指定し直す"
        ) from error
    if not isinstance(fields, dict):
        raise WebInputError(
            Check.MISTAKE.explain(f"{source_name}はJSONオブジェクトで指定してください"), next_action="{...}の形で書く"
        )
    unknown = sorted(set(fields) - QUESTION_KEYS)
    if unknown:
        raise WebInputError(
            Check.MISTAKE.explain(f"{source_name}に使えないキーがあります: " + "、".join(unknown)),
            next_action="question・choices・reason・verification・body・title・frontmatter・question_typeだけを使う",
        )
    raw_frontmatter = fields.get("frontmatter", {})
    if not isinstance(raw_frontmatter, dict):
        raise WebInputError(
            Check.MISTAKE.explain("frontmatterはJSONオブジェクトで指定してください"), next_action="frontmatterを{...}の形にする"
        )
    question_type = fields.get("question_type")
    if question_type is not None and not isinstance(question_type, str):
        raise WebInputError(
            Check.MISTAKE.explain("question_typeは文字列で指定してください"), next_action="question_typeを文字列にする"
        )
    body = fields.get("body", "")
    if not isinstance(body, str):
        raise WebInputError(Check.MISTAKE.explain("bodyは文字列で指定してください"), next_action="bodyへ問いの背景を文章で書く")
    title = fields.get("title")
    if title is not None and (not isinstance(title, str) or not title.strip() or "\n" in title.strip()):
        raise WebInputError(Check.MISTAKE.explain("titleは1行の文字列で指定してください"), next_action="titleを1行にするか省く")
    reason = fields.get("reason")
    verification = fields.get("verification")
    for key, value in (("reason", reason), ("verification", verification)):
        if value is not None and not isinstance(value, str):
            raise WebInputError(Check.MISTAKE.explain(f"{key}は文字列で指定してください"), next_action=f"{key}を文字列にする")
    question = _required_text(fields, "question", "問い")
    choices = parse_choices(fields.get("choices", []))
    return (
        QuestionInput(
            question=question,
            choices=choices,
            reason=reason.strip() if isinstance(reason, str) else None,
            verification=verification.strip() if isinstance(verification, str) else None,
            body=body,
            title=title.strip() if isinstance(title, str) else None,
        ),
        dict(raw_frontmatter),
        question_type,
    )


def validate_question(
    question: QuestionInput, *, require_grounds: bool, fixed_choices: Sequence[str] | None = None
) -> QuestionInput:
    """問いの投稿を検査する。固定の選択肢があれば置き換える。  pyfltr: allow-comment"""
    if "\n" in question.question:
        raise WebInputError(
            Check.MISTAKE.explain("問いは1文（1行）で書いてください"), next_action="背景はbodyへ移し、questionを1文にする"
        )
    reject_reserved_markup(question.body, what="質問の本文")
    if fixed_choices is not None:
        labels = [choice.label for choice in question.choices]
        if labels and labels != list(fixed_choices):
            raise WebInputError(Check.MISTAKE.explain("この回答形式の選択肢は固定です"), next_action="choicesを省く")
        question = dataclasses.replace(question, choices=tuple(Choice(label) for label in fixed_choices))
    if len(question.choices) < 2:
        raise WebInputError(
            Check.MISTAKE.explain("質問には選択肢が2つ以上必要です"),
            next_action=(
                'choicesへ{"label": "短い名前", "description": "選んだ結果"}を2件以上書く。選択肢に無い回答は自由記入で受ける'
            ),
        )
    if require_grounds:
        require_grounds_fields(question.reason, question.verification)
    return question


SOURCE_MARK_NEXT_ACTION = (
    "`agent-toolkit:confirm-with-user`の「確認要否の判定」で根拠を確かめる。確定した事実と採用済みWIを調べ、"
    "既決なら適用し、技術案の了承や担当が補った完成条件は自分で見直す。"
    "ユーザーの目的・外部仕様・選好・認可を変えるなら「[出所: ユーザー要件: 出典と変更点]」、"
    "過去の判断によらない問いなら「[出所: なし]」を理由の先頭に付ける。書けなければUWIにせず判断と結果を報告する"
)


def verification_next_action(omitted: str) -> str:
    """確かめ方の書き方の案内。省く時の書式だけが、JSONの項目と旧形式の行で違う。  pyfltr: allow-comment"""
    return (
        "確かめ方には、ユーザーが環境の状態を確かめて答える問いなら、環境ごとにそのまま貼り付けて実行できるコマンドと"
        f"各選択肢に当たる出力を、状態を確かめずに答えられる問い（選好・判断・認可）なら`{omitted}`と書く"
        "（基準は`agent-toolkit:draft-wi/references/draft-uwi.md`「ユーザーへ操作を依頼する場合」）"
    )


def require_grounds_fields(reason: str | None, verification: str | None) -> None:
    """尋ねる理由（出所の印付き）と確かめ方がある質問だけを保存させる。

    起草者が規範を読まずに保存しても、状態を尋ねる問いに確認手順を書く要件がこの拒否で届く（2026-12-08、
    手順のないUWIにユーザーが「確認手順も書いて。ユーザーに無駄に考えさせないで。」と回答した）。
    pyfltr: allow-comment
    """
    if not reason or _SOURCE_MARK.fullmatch(reason.strip()) is None:
        raise WebInputError(
            Check.MISTAKE.explain("尋ねる理由（reason）に出所の印と説明が必要です"),
            next_action=SOURCE_MARK_NEXT_ACTION,
        )
    if not verification or not verification.strip():
        raise WebInputError(
            Check.MISTAKE.explain("確かめ方（verification）が必要です"),
            next_action=verification_next_action("不要（<理由>）"),
        )


def question_post(question: QuestionInput, *, now: datetime.datetime | None = None, author: str = AUTHOR_AGENT) -> Post:
    return Post(
        id=new_id(),
        author=author,
        kind=KIND_QUESTION,
        at=now_iso(now),
        body=question.body.strip("\n"),
        question=question.question,
        choices=question.choices,
        reason=question.reason,
        verification=question.verification,
    )


def new_question_thread(question: QuestionInput, *, now: datetime.datetime | None = None, author: str = AUTHOR_AGENT) -> Thread:
    """1件目を問いとするスレッドを作る。

    `author`はユーザー自身が作る質問（`source`なし）で`AUTHOR_USER`にする。  pyfltr: allow-comment
    """
    return Thread(title=question.title or question.question, posts=(question_post(question, now=now, author=author),))


def new_report_thread(body: str, *, now: datetime.datetime | None = None, question: QuestionInput | None = None) -> Thread:
    """`# 報告:`などの表題で始まる報告の本文から、1件目の投稿を作る。

    `question`を渡すと、報告の本文を背景に持つ問い（事後承認）にする。
    pyfltr: allow-comment
    """
    lines = body.strip("\n").split("\n")
    title_line = lines[0].strip() if lines and lines[0].startswith("# ") else None
    if title_line is None:
        raise WebInputError(
            Check.MISTAKE.explain("報告の1行目は表題（# ）で始める"),
            next_action="本文の1行目を`# 報告: <要点>`にして保存し直す",
        )
    rest = "\n".join(lines[1:]).strip("\n")
    reject_reserved_markup(rest, what="報告の本文")
    post = (
        dataclasses.replace(question_post(question, now=now), body=rest)
        if question is not None
        else Post(id=new_id(), author=AUTHOR_AGENT, kind=KIND_REPORT, at=now_iso(now), body=rest)
    )
    return Thread(title=title_line.removeprefix("# ").strip(), posts=(post,))


def user_post(body: str, *, now: datetime.datetime | None = None) -> Post:
    reject_reserved_markup(body, what="回答")
    return Post(id=new_id(), author=AUTHOR_USER, kind=KIND_ANSWER, at=now_iso(now), body=body.strip("\n"))


def agent_post(body: str, *, kind: str, now: datetime.datetime | None = None, question: QuestionInput | None = None) -> Post:
    reject_reserved_markup(body, what="投稿の本文")
    if question is not None:
        return dataclasses.replace(question_post(question, now=now), body=question.body.strip("\n"))
    if not body.strip():
        raise WebInputError(Check.MISTAKE.explain("投稿の本文が空です"), next_action="ユーザーへ伝える文章を書いて指定し直す")
    return Post(id=new_id(), author=AUTHOR_AGENT, kind=kind, at=now_iso(now), body=body.strip("\n"))


def delivery_key(filename: str, post: Post) -> str:
    """投稿ごとに1回だけ届けるための記録の鍵。  pyfltr: allow-comment"""
    return f"{filename}#{post.id}"


def question_message(
    question: QuestionInput,
    *,
    frontmatter: Mapping[str, object] | None = None,
    now: datetime.datetime | None = None,
) -> str:
    """質問の入力を、`atk wi add`へ渡す本文（frontmatterとスレッド形式の本文）にする。

    コードが自動で作るUWIと、`--question-file`の読み込みが使う。
    pyfltr: allow-comment
    """
    from agent_toolkit._atk.wi import frontmatter as _frontmatter

    body = new_question_thread(question, now=now).render()
    return _frontmatter.serialize_frontmatter(dict(frontmatter), body) if frontmatter else body


def add_agent_post(text: str, post: Post) -> tuple[str, str]:
    """WIファイルの全文へエージェントの投稿を足し、更新後の全文と足した投稿の文字列を返す。

    操作の承認を持つUWIでは、投稿後の問いと回答で承認を結び直す（聞き直しの後は前の回答を承認に使わない）。
    ユーザーの投稿への返事と閉じる一言には、ユーザーが確認するまで判断待ちに残す印を付ける。
    回答を待つ問いは印がなくても判断待ちに残る。
    pyfltr: allow-comment
    """
    from agent_toolkit._atk.wi import frontmatter as _frontmatter
    from agent_toolkit._common import operation_approvals

    parsed = _frontmatter.parse_frontmatter(text)
    if parsed is None:
        raise WebInputError("UWIのfrontmatterを読めません", next_action="`atk wi show <ファイル名>`で保存内容を確かめる")
    metadata, body = parsed
    try:
        thread = parse(body)
    except ThreadFormatError as error:
        raise WebInputError(
            f"UWIのスレッドを読めません（{error}）", next_action="`atk wi show <ファイル名>`で投稿の標識を確かめる"
        ) from error
    updated = thread.with_posts([*thread.posts, post])
    if post.kind == KIND_QUESTION:
        metadata.pop("unconfirmed_reply", None)
    elif any(item.author == AUTHOR_USER for item in thread.posts):
        metadata["unconfirmed_reply"] = True
    if "permission_request" in metadata or "operation_approval" in metadata:
        approval = updated.approval()
        if approval is not None:
            question, answer = approval
            operation_approvals.bind_answer(
                metadata,
                question.approval_text(),
                answer.body if answer is not None else "",
                choices=[choice.label for choice in question.choices],
            )
    inserted = post.marker() + ("\n\n" + post.body.strip() if post.body.strip() else "") + "\n"
    return _frontmatter.serialize_frontmatter(metadata, updated.render()), inserted


def has_unconfirmed_reply(metadata: Mapping[str, object]) -> bool:
    """ユーザーの投稿の後に付いたエージェントの投稿を、ユーザーがまだ確認していないかを返す。  pyfltr: allow-comment"""
    return metadata.get("unconfirmed_reply") in (True, "true")


def leaves_user_post_unanswered(body: str) -> bool:
    """最後の投稿が、選択肢だけではないユーザーの投稿かを返す。  pyfltr: allow-comment"""
    thread = parse_or_none(body) if is_thread(body) else None
    if thread is None or not thread.posts or (last := thread.posts[-1]).author != AUTHOR_USER:
        return False
    choices = next((post.choices for post in reversed(thread.posts) if post.kind == KIND_QUESTION), ())
    return last.body.strip() not in {choice.label for choice in choices}


def last_user_post(text: str) -> Post | None:
    """WIファイルの全文から、最後のユーザーの投稿を返す。旧形式と投稿がない時は`None`。  pyfltr: allow-comment"""
    thread = parse_or_none(body_of(text)) if is_thread(text) else None
    return next((post for post in reversed(thread.posts) if post.is_user), None) if thread is not None else None


def unread_user_posts(text: str, read_id: str | None) -> tuple[Post, ...]:
    """`read_id`まで読んだエージェントが、まだ読んでいないユーザーの投稿を返す。

    投稿は書き直すとIDが変わる。IDの指定がないか、もう無いIDなら、最後のエージェントの投稿より後を読んでいないものとする。
    pyfltr: allow-comment
    """
    last = last_user_post(text)
    if last is None or last.id == read_id:
        return ()
    posts = parse(body_of(text)).posts
    index = next((index for index, post in enumerate(posts) if post.id == read_id), None)
    if index is None:
        index = max((index for index, post in enumerate(posts) if not post.is_user), default=-1)
    return tuple(post for post in posts[index + 1 :] if post.is_user) or (last,)


def unread_message(filename: str, posts: Sequence[Post]) -> str:
    """読んでいないユーザーの投稿の本文とIDを、拒否の表示に使う文にする。  pyfltr: allow-comment"""
    shown = "\n\n".join(
        f"- {display_time.format_display_iso(post.at, seconds=True)}（ID: {post.id}）\n\n{post.body.strip()}" for post in posts
    )
    return f"{filename} のユーザーの投稿:\n\n{shown}"


def add_closing_post(text: str, message: str, *, now: datetime.datetime | None = None) -> str:
    """閉じる一言をスレッドへ足した全文を返す。スレッド形式でないUWIには足せない。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import frontmatter as _frontmatter

    parsed = _frontmatter.parse_frontmatter(text)
    if parsed is None or parsed[0].get("type") != "uwi" or not is_thread(parsed[1]):
        raise WebInputError(
            Check.MISTAKE.explain("閉じる一言はスレッド形式のUWIにだけ書ける"),
            next_action="--replyを外すか、対象をスレッド形式のUWIだけにする",
        )
    return add_agent_post(text, agent_post(message, kind=KIND_CLOSING, now=now))[0]
