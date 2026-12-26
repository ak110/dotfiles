from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import re
import shlex
import uuid
from collections.abc import Mapping, Sequence

from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import display_time
from agent_toolkit._common.rejection import Check

POST_MARKER_PREFIX = "<!-- atk-uwi-post "

THREAD_END_MARKER = "<!-- atk-uwi-thread-end -->"

AUTHOR_AGENT = "agent"
AUTHOR_USER = "user"

KIND_QUESTION = "question"

KIND_REPLY = "reply"

KIND_CLOSING = "closing"

KIND_REPORT = "report"

KIND_ANSWER = "answer"

AGENT_KINDS = (KIND_QUESTION, KIND_REPLY, KIND_CLOSING, KIND_REPORT)

POST_APPROVAL_QUESTION = "この対応で問題ありませんか？"

YES_NO_CHOICES = ("はい", "いいえ")

_USER_KINDS = ((AUTHOR_USER, KIND_ANSWER), (AUTHOR_USER, KIND_QUESTION))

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
        return POST_MARKER_PREFIX + encoded.replace("<", "\\u003c").replace(">", "\\u003e") + " -->"

    def approval_text(self) -> str:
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

    def latest_question_index(self) -> int | None:
        return next((index for index in range(len(self.posts) - 1, -1, -1) if self.posts[index].kind == KIND_QUESTION), None)

    def last_agent_index(self) -> int | None:
        return next((index for index in range(len(self.posts) - 1, -1, -1) if self.posts[index].is_agent), None)

    def awaiting_answer(self) -> bool:
        index = self.latest_question_index()
        return index is not None and not any(post.is_user for post in self.posts[index + 1 :])

    def answered(self) -> bool:
        return not self.awaiting_answer() and any(post.is_user for post in self.posts)

    def pending_user_posts(self) -> tuple[Post, ...]:
        index = self.last_agent_index()
        return tuple(post for post in self.posts[(-1 if index is None else index) + 1 :] if post.is_user)

    def has_user_post(self) -> bool:
        return any(post.is_user for post in self.posts)

    def approval(self) -> tuple[Post, Post | None] | None:
        index = self.latest_question_index()
        if index is None:
            return None
        users = [post for post in self.posts[index + 1 :] if post.is_user]
        return self.posts[index], users[-1] if users else None

    def editable_user_post(self) -> Post | None:
        return self.posts[-1] if self.posts and self.posts[-1].is_user else None

    def own_question_editable(self) -> bool:
        first = self.posts[0] if self.posts else None
        return (
            first is not None
            and (first.author, first.kind) == (AUTHOR_USER, KIND_QUESTION)
            and not any(post.is_agent for post in self.posts)
        )

    def notifiable_agent_posts(self) -> tuple[Post, ...]:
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
    if parse_or_none(body) is None:
        return None
    for index, line in enumerate(body.replace("\r\n", "\n").split("\n")):
        if line.startswith(POST_MARKER_PREFIX) and _decode_post(line, "").is_user:
            return index + 1
    return None


def parse_or_none(body: str) -> Thread | None:
    if not is_thread(body):
        return None
    try:
        return parse(body)
    except ThreadFormatError:
        return None


def readable(thread: Thread) -> str:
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
    return f"# {thread.title}\n\n{thread.posts[0].body.strip()}\n"


def body_of(text: str) -> str:
    from agent_toolkit._atk.wi.frontmatter import parse_frontmatter

    parsed = parse_frontmatter(text)
    return parsed[1] if parsed is not None else text


def now_iso(now: datetime.datetime | None = None) -> str:
    return (now or datetime.datetime.now()).astimezone().isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def reject_reserved_markup(text: str, *, what: str) -> None:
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


def _one_line(text: str) -> str:
    return " ".join(line.strip() for line in text.splitlines() if line.strip())


_TITLE_LIMIT = 200


def split_title(body: str) -> tuple[str, str]:
    first, _separator, rest = body.strip().partition("\n")
    title = re.sub(r"^#{1,6}\s+", "", first).strip()
    rest = rest.strip("\n")
    if len(title) <= _TITLE_LIMIT:
        return title, rest
    return title[: _TITLE_LIMIT - 1] + "…", (title + "\n\n" + rest).strip("\n")


QUESTION_KEYS = frozenset(("question", "choices", "reason", "verification", "body", "title", "frontmatter", "question_type"))


@dataclasses.dataclass(frozen=True)
class QuestionInput:
    question: str
    choices: tuple[Choice, ...]
    reason: str | None
    verification: str | None
    body: str = ""
    title: str | None = None


def question_input_from_json(
    text: str, *, source_name: str = "質問の入力"
) -> tuple[QuestionInput, dict[str, object], str | None]:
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
    if title is not None and not isinstance(title, str):
        raise WebInputError(Check.MISTAKE.explain("titleは文字列で指定してください"), next_action="titleを文字列にするか省く")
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
            title=_one_line(title) if isinstance(title, str) else None,
        ),
        dict(raw_frontmatter),
        question_type,
    )


def validate_question(
    question: QuestionInput, *, require_grounds: bool, fixed_choices: Sequence[str] | None = None
) -> QuestionInput:
    question = dataclasses.replace(question, question=_one_line(question.question))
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


def require_grounds_fields(reason: str | None, verification: str | None) -> None:
    """尋ねる理由と確かめ方がある質問だけを保存させる。書き方は問わない。

    起草者が規範を読まずに保存しても、状態を尋ねる問いに確認手順を書く要件がこの拒否で届く（2026-12-08、
    手順のないUWIにユーザーが「確認手順も書いて。ユーザーに無駄に考えさせないで。」と回答した）。
    pyfltr: allow-comment(判断の理由)
    """
    if not reason or not reason.strip():
        raise WebInputError(
            Check.MISTAKE.explain("尋ねる理由（reason）が必要です"),
            next_action=(
                "`agent-toolkit:confirm-with-user`の「確認要否の判定」で根拠を確かめる。既決なら適用し、"
                "技術案の了承や担当が補った完成条件は自分で見直す。ユーザーだけが決める事項なら、その理由をreasonに書く。"
                "書けなければUWIにせず判断と結果を報告する"
            ),
        )
    if not verification or not verification.strip():
        raise WebInputError(
            Check.MISTAKE.explain("確かめ方（verification）が必要です"),
            next_action=(
                "ユーザーが環境の状態を確かめて答える問いなら、環境ごとにそのまま貼り付けて実行できるコマンドと"
                "各選択肢に当たる出力を、状態を確かめずに答えられる問い（選好・判断・認可）なら、確かめる操作が要らない理由を書く"
                "（基準は`agent-toolkit:draft-wi/references/draft-uwi.md`「ユーザーへ操作を依頼する場合」）"
            ),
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
    return Thread(title=question.title or question.question, posts=(question_post(question, now=now, author=author),))


def new_report_thread(body: str, *, now: datetime.datetime | None = None, question: QuestionInput | None = None) -> Thread:
    title, rest = split_title(body)
    reject_reserved_markup(rest, what="報告の本文")
    post = (
        dataclasses.replace(question_post(question, now=now), body=rest)
        if question is not None
        else Post(id=new_id(), author=AUTHOR_AGENT, kind=KIND_REPORT, at=now_iso(now), body=rest)
    )
    return Thread(title=title, posts=(post,))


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
    return f"{filename}#{post.id}"


def question_message(
    question: QuestionInput,
    *,
    frontmatter: Mapping[str, object] | None = None,
    now: datetime.datetime | None = None,
) -> str:
    from agent_toolkit._atk.wi import frontmatter as _frontmatter

    body = new_question_thread(question, now=now).render()
    return _frontmatter.serialize_frontmatter(dict(frontmatter), body) if frontmatter else body


def add_agent_post(text: str, post: Post, *, read_post: str | None) -> tuple[str, str]:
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
    if unread := unread_user_posts(text, read_post):
        raise WebInputError(
            Check.MISTAKE.explain("最後のユーザーの投稿を読んだと確かめられない。\n" + unread_message("保存済みのUWI", unread)),
            next_action="上の投稿を読み、投稿する本文が答えになっているかを確かめてからやり直す",
        )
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


def add_record(text: str, record: str) -> tuple[str, str]:
    inserted = f"\n{record.strip()}\n"
    return text.rstrip("\n") + "\n" + inserted, inserted


def has_unconfirmed_reply(metadata: Mapping[str, object]) -> bool:
    return metadata.get("unconfirmed_reply") in (True, "true")


def leaves_user_post_unanswered(body: str) -> bool:
    thread = parse_or_none(body) if is_thread(body) else None
    if thread is None or not thread.posts or (last := thread.posts[-1]).author != AUTHOR_USER:
        return False
    choices = next((post.choices for post in reversed(thread.posts) if post.kind == KIND_QUESTION), ())
    return last.body.strip() not in {choice.label for choice in choices}


def last_user_post(text: str) -> Post | None:
    thread = parse_or_none(body_of(text)) if is_thread(text) else None
    return next((post for post in reversed(thread.posts) if post.is_user), None) if thread is not None else None


def disposition_guide(name: str, post_id: str) -> str:
    example = {name: {"artifact": "<ファイル名>の<反映箇所>に、<回答から決めたこと>と書いた", "post": post_id}}
    return (
        f"閉じる時の指定の例: --answer-dispositions {shlex.quote(json.dumps(example, ensure_ascii=False))}"
        '（artifactはAWI名だけでは断る。保存しないなら、代わりに"reason": "<保存対象外の理由>"を書く）'
    )


def unread_user_posts(text: str, read_id: str | None) -> tuple[Post, ...]:
    last = last_user_post(text)
    if last is None or last.id == read_id:
        return ()
    posts = parse(body_of(text)).posts
    index = next((index for index, post in enumerate(posts) if post.id == read_id), None)
    if index is None:
        index = max((index for index, post in enumerate(posts) if not post.is_user), default=-1)
    return tuple(post for post in posts[index + 1 :] if post.is_user) or (last,)


def unread_message(filename: str, posts: Sequence[Post]) -> str:
    shown = "\n\n".join(
        f"- {display_time.format_display_iso(post.at, seconds=True)}（ID: {post.id}）\n\n{post.body.strip()}" for post in posts
    )
    return f"{filename} のユーザーの投稿:\n\n{shown}"


def add_closing_post(text: str, message: str, *, now: datetime.datetime | None = None) -> str:
    from agent_toolkit._atk.wi import frontmatter as _frontmatter

    parsed = _frontmatter.parse_frontmatter(text)
    if parsed is None or parsed[0].get("type") != "uwi" or not is_thread(parsed[1]):
        raise WebInputError(
            Check.MISTAKE.explain("閉じる一言はスレッド形式のUWIにだけ書ける"),
            next_action="--replyを外すか、対象をスレッド形式のUWIだけにする",
        )
    # 読んだ確認は、採否の前の検査（`transition_preflight.answer_disposition_notes`）が済ませている。
    # pyfltr: allow-comment(連動先)
    last = last_user_post(text)
    post = agent_post(message, kind=KIND_CLOSING, now=now)
    return add_agent_post(text, post, read_post=last.id if last is not None else None)[0]
