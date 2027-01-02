import base64
import collections.abc
import datetime
import functools
import html
import json
import math
import pathlib
import re
import typing

import markdown_it
import mdit_py_plugins.footnote

from agent_toolkit._atk.serve import markdown_links, markdown_tables, markdown_user_breaks, uwi_thread_view
from agent_toolkit._atk.wi import archive, frontmatter, origin_list, origins
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import rating as wi_rating
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi import user_comment as user_comment_mutations
from agent_toolkit._atk.wi import user_text as wi_user_text
from agent_toolkit._atk.wi import uwi as uwi_mutations
from agent_toolkit._atk.wi import uwi_body as wi_uwi_body
from agent_toolkit._atk.wi import uwi_scan as wi_uwi_scan
from agent_toolkit._atk.wi import uwi_thread as wi_uwi_thread
from agent_toolkit._atk.wi.formatters import uwi_question_line
from agent_toolkit._atk.wi.layout import entry_state_of, iter_entry_paths
from agent_toolkit._common import wi_archive
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME
lazy from agent_toolkit._atk.wi import listing as wi_listing

type JsonObject = dict[str, typing.Any]

_ENTRY_STATES = set(wi_constants.WI_STATES)


PERIOD_WEEKS = {"2w": 2, "4w": 4, "8w": 8}


_CREATED_AT_RE = re.compile(r"(\d{8}-\d{6})-")


MARKDOWN = (
    markdown_it.MarkdownIt("gfm-like", {"html": False, "linkify": False})
    .use(mdit_py_plugins.footnote.footnote_plugin)
    .use(markdown_tables.plugin)
    .use(markdown_links.plugin)
    .use(markdown_user_breaks.plugin)
)
# 規則の表は初回の整形で作られる。複数のスレッドが同時に初回を動かすと、作りかけの表で整形した結果が残る。
# pyfltr: allow-comment(外部制約)
MARKDOWN.render("*a*")


class WebApiInputError(ValueError):
    pass


def _without_source_frontmatter(message: str) -> str:
    parsed = frontmatter.parse_frontmatter(message)
    if parsed is None:
        return message
    metadata, body = parsed
    normalized_metadata = dict(metadata)
    normalized_metadata.pop("source", None)
    if not normalized_metadata:
        return body
    return frontmatter.serialize_frontmatter(normalized_metadata, body)


def _summary(body: str, kind: str) -> str:
    if kind == wi_constants.WI_TYPE_UWI:
        return uwi_question_line(body).removeprefix("# ").strip()[:160]
    lines = [line.strip() for line in body.splitlines() if line.strip() and not line.startswith("## ")]
    return lines[0][:160] if lines else ""


def _created_at(filename: str) -> datetime.datetime | None:
    """読めない名前は`None`を返す。
    一覧の期間の起点に更新時刻を使わないのは、Gitの取得や同期で変わり、作成からの経過を表さないためである。
    pyfltr: allow-comment(判断の理由)
    """
    match = _CREATED_AT_RE.match(filename)
    if match is None:
        return None
    try:
        return datetime.datetime.strptime(match.group(1), "%Y%m%d-%H%M%S")
    except ValueError:
        return None


class _Notifications(typing.TypedDict, total=False):
    notify_posts: list[str]
    notice_unreadable: bool
    question_posts: list[str]
    first_post: str


class _Entry(_Notifications):
    kind: str
    state: str
    filename: str
    merge_branch: str | None
    merge_pending: bool
    priority: typing.NotRequired[wi_constants.Priority]
    answered: bool | None
    report: bool
    unconfirmed_reply: typing.NotRequired[bool]
    reply_unfinished: typing.NotRequired[bool]
    awaiting_observation: bool
    cooldown_until: str | None
    plan: bool
    target_repo: object
    source: object
    summary: str
    updated_at: str


class _Branch(typing.TypedDict, total=False):
    target_branch: str


class _OwnedEntry(_Entry, _Branch):
    owner: wi_listing.OwnerDescription | None


class ListEntry(_OwnedEntry):
    notice_path: typing.NotRequired[str]
    target_repo_name: typing.NotRequired[str]
    target_repo_id: typing.NotRequired[str]
    ready: bool
    division: str | None
    startable_together: bool
    blocked: bool
    blocked_reason: str | None
    waiting_for_answer: bool


class NotificationEntry(_Entry):
    notice_path: typing.NotRequired[str]


class Detail(_OwnedEntry):
    origins: typing.NotRequired[list[origin_list.Origin]]
    referenced_wi_names: list[str]
    content: str
    content_html: str
    body_html: str
    frontmatter_entries: list[dict[str, typing.Any]]
    confirm_plan: bool
    question_type: str
    choices: list[str]
    answer: str | None
    ratable: bool
    rating: str | None
    user_comment: str | None
    user_comment_editable: bool
    thread: bool
    thread_broken: typing.NotRequired[bool]
    answer_editable: typing.NotRequired[bool]
    awaiting_answer: typing.NotRequired[bool]
    posts: typing.NotRequired[list[dict[str, object]]]


class BatchResult(typing.TypedDict):
    filenames: list[str]
    mapping: dict[str, str]
    skipped: list[str]
    warnings: list[str]


def _notification_fields(kind: str, body: str, thread: wi_uwi_thread.Thread | None, *, report: bool) -> _Notifications:
    if thread is None:
        # Gitの受信などが書いている途中の内容を、問いのない項目とみなして通知済みにしない。 pyfltr: allow-comment(判断の理由)
        legacy = kind == wi_constants.WI_TYPE_UWI and not wi_uwi_thread.is_thread(body)
        complete = kind == wi_constants.WI_TYPE_AWI or legacy and (report or wi_uwi_body.ANSWER_HEADING in body)
        return {} if complete else {"notify_posts": [], "notice_unreadable": True}
    return {
        "notify_posts": [post.id for post in thread.notifiable_agent_posts()],
        "question_posts": [post.id for post in thread.posts if post.is_agent and post.kind == wi_uwi_thread.KIND_QUESTION],
        "first_post": thread.posts[0].id,
    }


def _local_isoformat(value: datetime.datetime) -> str:
    try:
        return value.astimezone().isoformat()
    # 無期限の意味で書いた9999年末などは、時差を直すと`datetime`の範囲を出る。 pyfltr: allow-comment(外部制約)
    except OverflowError:
        return value.isoformat()


def _entry(
    path: pathlib.Path,
    kind: str,
    state: str,
    text: str,
    metadata: dict[str, typing.Any],
    body: str,
    updated_at: str | None = None,
) -> _Entry:
    report = kind == wi_constants.WI_TYPE_UWI and wi_uwi_scan.is_report(text)
    answered = wi_uwi_scan.is_uwi_answered(text) if kind == wi_constants.WI_TYPE_UWI and not report else None
    thread = wi_uwi_thread.parse_or_none(body) if kind == wi_constants.WI_TYPE_UWI else None
    cooldown = wi_readiness.applicable_cooldown_until(kind, metadata.get("cooldown_until"))
    merge_branch = wi_filters.merge_branch(kind, metadata)
    return {
        "kind": kind,
        "state": state,
        "filename": path.name,
        "merge_branch": merge_branch,
        "merge_pending": wi_filters.is_merge_pending(state, merge_branch),
        **wi_constants.priority_field(metadata, kind),
        "answered": answered,
        "report": report,
        **({"unconfirmed_reply": True} if wi_uwi_thread.has_unconfirmed_reply(metadata) else {}),
        **({"reply_unfinished": True} if report and wi_uwi_scan.reply_unfinished(state, metadata, text) else {}),
        "awaiting_observation": frontmatter.awaiting_observation(kind, state, metadata),
        "cooldown_until": _local_isoformat(cooldown) if cooldown is not None else None,
        "plan": kind == wi_constants.WI_TYPE_AWI and isinstance(metadata.get("plan_file"), str),
        "target_repo": _json_compatible(metadata.get("target_repo")),
        "source": _json_compatible(metadata.get("source")),
        "summary": _summary(body, kind),
        **_notification_fields(kind, body, thread, report=report),
        "updated_at": updated_at
        if updated_at is not None
        else datetime.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(),
    }


def _branch_field(branch: str | None) -> _Branch:
    return {} if branch is None else {wi_branches.KEY: branch}


def _cooling_down(kind: str | None, state: str, metadata: dict[str, typing.Any], now: datetime.datetime) -> bool:
    until = wi_readiness.applicable_cooldown_until(kind, metadata.get("cooldown_until"))
    return state == wi_constants.WI_STATE_INBOX and until is not None and until > now


def _json_sort_key(value: typing.Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_compatible(value: typing.Any, active_ids: set[int] | None = None) -> typing.Any:
    active = set() if active_ids is None else active_ids
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, collections.abc.Mapping):
        value_id = id(value)
        if value_id in active:
            return "[Circular]"
        active.add(value_id)
        try:
            if all(isinstance(key, str) for key in value):
                return {key: _json_compatible(item, active) for key, item in value.items()}
            return {
                "__mapping__": [
                    {
                        "key": {
                            "type": type(key).__name__,
                            "value": _json_compatible(key, active),
                        },
                        "value": _json_compatible(item, active),
                    }
                    for key, item in value.items()
                ]
            }
        finally:
            active.remove(value_id)
    if isinstance(value, (list, tuple)):
        value_id = id(value)
        if value_id in active:
            return "[Circular]"
        active.add(value_id)
        try:
            return [_json_compatible(item, active) for item in value]
        finally:
            active.remove(value_id)
    if isinstance(value, (set, frozenset)):
        value_id = id(value)
        if value_id in active:
            return "[Circular]"
        active.add(value_id)
        try:
            normalized = [_json_compatible(item, active) for item in value]
        finally:
            active.remove(value_id)
        return sorted(normalized, key=_json_sort_key)
    return str(value)


def _json_compatible_mapping_entries(
    value: collections.abc.Mapping[typing.Any, typing.Any],
) -> list[dict[str, typing.Any]]:
    active = {id(value)}
    try:
        return [
            {
                "key": {
                    "type": type(key).__name__,
                    "value": _json_compatible(key, active),
                },
                "value": _json_compatible(item, active),
            }
            for key, item in value.items()
        ]
    finally:
        active.remove(id(value))


def _render_frontmatter_table(metadata: dict[str, typing.Any]) -> str:
    if not metadata:
        return ""
    rows: list[str] = []
    for key, value in metadata.items():
        normalized = _json_compatible(value)
        if isinstance(normalized, (dict, list)):
            formatted = json.dumps(normalized, ensure_ascii=False, indent=2, allow_nan=False)
            cell = f"<pre>{html.escape(formatted)}</pre>"
        else:
            cell = html.escape("" if normalized is None else str(normalized))
        rows.append(f"<tr><th>{html.escape(str(key))}</th><td>{cell}</td></tr>")
    return '<table class="frontmatter">' + "".join(rows) + "</table>"


@functools.lru_cache(maxsize=128)
def render_content(text: str) -> str:
    parsed = frontmatter.parse_frontmatter(text)
    if parsed is None:
        return MARKDOWN.render(text)
    metadata, body = parsed
    table = _render_frontmatter_table(metadata)
    return table + MARKDOWN.render(body)


@functools.lru_cache(maxsize=128)
def _render_body(text: str) -> str:
    parsed = frontmatter.parse_frontmatter(text)
    metadata, body = parsed if parsed is not None else ({}, text)
    written = wi_user_text.written_lines(body, wi_constants.normalized_wi_type(metadata.get("type")), metadata)
    return markdown_user_breaks.render(MARKDOWN, body, written)


def _question_metadata(metadata: dict[str, typing.Any], kind: str) -> tuple[str, list[str]]:
    if kind != wi_constants.WI_TYPE_UWI:
        return wi_constants.QUESTION_TYPE_FREE_FORM, []
    raw_type = metadata.get("question_type")
    question_type = (
        raw_type
        if isinstance(raw_type, str) and raw_type in wi_constants.STORED_QUESTION_TYPES
        else wi_constants.QUESTION_TYPE_FREE_FORM
    )
    if question_type == wi_constants.QUESTION_TYPE_POST_APPROVAL:
        return question_type, list(wi_constants.POST_APPROVAL_CHOICES)
    if question_type != wi_constants.QUESTION_TYPE_CHOICE:
        return question_type, []
    raw_choices = metadata.get("choices")
    if isinstance(raw_choices, str):
        return question_type, [choice.strip() for choice in raw_choices.split(",") if choice.strip()]
    if isinstance(raw_choices, list) and all(isinstance(choice, str) and choice.strip() for choice in raw_choices):
        return question_type, [choice.strip() for choice in raw_choices]
    return question_type, []


def _uwi_answer(text: str, kind: str) -> str | None:
    if kind != wi_constants.WI_TYPE_UWI or uwi_mutations.ANSWER_MARKER not in text:
        return None
    return text.rsplit(uwi_mutations.ANSWER_MARKER, maxsplit=1)[1].strip() or None


def read_detail(
    private_notes: pathlib.Path, path: pathlib.Path | None, filename: str, normalized: str, text: str | None = None
) -> Detail:
    try:
        updated_at = None
        if path is not None and text is not None:
            updated_at = datetime.datetime.now().astimezone().isoformat()
        elif path is None:
            records = wi_archive.records(private_notes, [normalized])
            if normalized not in records:
                raise FileNotFoundError(filename)
            record = records[normalized]
            path = private_notes / record.path
            text = archive.bodies(private_notes, records)[normalized]
            updated_at = record.closed_at or ""
        else:
            text = path.read_text(encoding="utf-8")
        try:
            state = entry_state_of(path, text)
        except ActionableError:
            state = "unknown"
        parsed = frontmatter.parse_frontmatter(text)
        metadata = parsed[0] if parsed is not None else {}
        body = parsed[1] if parsed is not None else text.removeprefix("\ufeff")
        kind = wi_constants.normalized_wi_type(metadata.get("type"))
        question_type, choices = _question_metadata(metadata, kind or "unknown")
        detail_entry: _OwnedEntry = {
            **_entry(path, kind or "unknown", state, text, metadata, body, updated_at),
            **_branch_field(wi_branches.target_branch(metadata, metadata.get("target_repo"), wi_branches.registry())),
            "owner": wi_listing.OwnerView().describe(path.name, metadata)
            if state == wi_constants.WI_STATE_PROCESSING
            else None,
        }
        ratable, rating = wi_rating.ratable(metadata), wi_rating.rating_of(metadata)
        # 撤去した観測待ちの記録は本文の節で読めるので、同じ内容の値と節の終端の目印を画面に出さない。
        # 質問の送信前レビューの記録は、保存済みのUWIにだけ残る長文で、答える時に使わない。
        # ユーザーの評価は、押したボタンの見た目で示す。
        # pyfltr: allow-comment(判断の理由)
        hidden = (
            "observation",
            "question_review",
            "permission_request",
            "operation_approval",
            "operation_approval_last_use",
            "legacy_operation_approval",
            wi_rating.KEY,
        )
        metadata = {key: value for key, value in metadata.items() if key not in hidden}
        display_text = text.replace("\n<!-- atk:observation-record:end -->\n", "\n")
        if kind == wi_constants.WI_TYPE_UWI and uwi_mutations.ANSWER_MARKER in text:
            before_answer, answer = text.rsplit(uwi_mutations.ANSWER_MARKER, 1)
            display_text = before_answer + answer
        try:
            extracted_comment = user_comment_mutations.extract_user_comment(text)
        except user_comment_mutations.UserCommentError:
            extracted_comment = None
            comment_editable = False
        else:
            comment_editable = (
                state in {wi_constants.WI_STATE_INBOX, wi_constants.WI_STATE_HOLD}
                and kind == wi_constants.WI_TYPE_AWI
                and wi_filters.normalized_source(metadata.get("source")) is not None
            )
        other_names_possible = ".md" in DATED_NAME.sub("", display_text)
        names = (
            {
                candidate.name
                for candidate in iter_entry_paths(private_notes)
                if candidate.name != normalized and candidate.name in display_text and not DATED_NAME.fullmatch(candidate.name)
            }
            if other_names_possible
            else set()
        )
        thread_fields = (
            uwi_thread_view.detail_fields(
                body,
                functools.partial(markdown_user_breaks.render, MARKDOWN),
                closed=state in {wi_constants.WI_STATE_ADOPTED, wi_constants.WI_STATE_REJECTED},
            )
            if kind == wi_constants.WI_TYPE_UWI
            else None
        )
        if thread_fields is not None:
            thread_choices = thread_fields["choices"]
            if question_type != wi_constants.QUESTION_TYPE_POST_APPROVAL:
                question_type = wi_constants.QUESTION_TYPE_CHOICE if thread_choices else question_type
            choices = thread_choices if isinstance(thread_choices, list) else []
        return {
            **detail_entry,
            "referenced_wi_names": sorted(names),
            **({"origins": listed} if (listed := origin_list.read(private_notes, origins.parents(metadata))) else {}),
            "confirm_plan": wi_constants.is_confirm_plan(metadata),
            "content": text,
            "content_html": (
                _render_frontmatter_table(metadata)
                + (
                    str(thread_fields["body_html"])
                    if thread_fields is not None and "body_html" in thread_fields
                    else _render_body(display_text)
                )
            ),
            "body_html": _render_body(display_text),
            "frontmatter_entries": (
                _json_compatible_mapping_entries(metadata) if isinstance(metadata, collections.abc.Mapping) else []
            ),
            "question_type": question_type,
            "choices": choices,
            "answer": _uwi_answer(text, kind or "unknown"),
            "ratable": ratable,
            "rating": rating,
            "user_comment": extracted_comment,
            "user_comment_editable": comment_editable,
            "thread": False,
            **(thread_fields or {}),
        }
    except FileNotFoundError as error:
        raise FileNotFoundError(filename) from error
