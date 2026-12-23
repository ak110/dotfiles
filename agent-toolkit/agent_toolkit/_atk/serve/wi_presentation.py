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

from agent_toolkit._atk.serve import uwi_thread_view
from agent_toolkit._atk.wi import archive, frontmatter
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import observation_record as wi_observation_record
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi import user_comment as user_comment_mutations
from agent_toolkit._atk.wi import uwi as uwi_mutations
from agent_toolkit._atk.wi import uwi_scan as wi_uwi_scan
from agent_toolkit._atk.wi import uwi_thread as wi_uwi_thread
from agent_toolkit._atk.wi.formatters import uwi_question_line
from agent_toolkit._atk.wi.layout import entry_state_of, iter_entry_paths
from agent_toolkit._common import wi_archive
from agent_toolkit._common.markdown_headings import normalize_newlines, top_level_atx_headings
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME
lazy from agent_toolkit._atk.wi import listing as wi_listing

type JsonObject = dict[str, typing.Any]

_ENTRY_STATES = set(wi_constants.WI_STATES)


PERIOD_WEEKS = {"2w": 2, "4w": 4, "8w": 8}
"""一覧の期間の指定と週数。`all`は期間で限定しない。  pyfltr: allow-comment"""


_CREATED_AT_RE = re.compile(r"(\d{8}-\d{6})-")
"""WIファイル名の先頭にある作成日時。`atk wi add`がローカル時刻で付ける。  pyfltr: allow-comment"""


MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": False, "linkify": False}).use(mdit_py_plugins.footnote.footnote_plugin)


class WebApiInputError(ValueError):
    pass


def _terminal_processing_time(text: str) -> datetime.datetime | None:
    lines = normalize_newlines(text).split("\n")
    headings = top_level_atx_headings(text, 2)
    matching = [index for index, (_, title) in enumerate(headings) if title == "処理結果"]
    if not matching:
        return None
    position = matching[-1]
    token = headings[position][0]
    assert token.map is not None
    following = headings[position + 1][0] if position + 1 < len(headings) else None
    end = following.map[0] if following is not None and following.map is not None else len(lines)
    prefix = "- 処理日時: "
    section = lines[token.map[1] : end]
    timestamps = [line.removeprefix(prefix) for line in section if line.startswith(prefix)]
    if len(timestamps) != 1:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(timestamps[0])
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(datetime.UTC)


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
    """WIファイル名の先頭の作成日時をローカル時刻として返す。読めない名前は`None`を返す。  pyfltr: allow-comment

    一覧の期間の起点に更新時刻を使わないのは、Gitの取得や同期で変わり、作成からの経過を表さないためである。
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
    """新しいUWIと投稿の通知が見る項目。着手できるかの計算を含まない。  pyfltr: allow-comment"""

    notice_path: typing.NotRequired[str]


class QueueRow(typing.TypedDict):
    filename: str
    kind: str
    state: str
    ready: bool
    merge_branch: bool
    depends_on: object
    cooldown_until: object
    answered: bool | None
    in_process_loop: bool
    """どこかの場所のprocess-loopかその委譲先が処理中。  pyfltr: allow-comment"""
    observation_only: bool
    """反映後の観測だけが残る。  pyfltr: allow-comment"""


class Detail(_OwnedEntry):
    referenced_wi_names: list[str]
    content: str
    content_html: str
    body_html: str
    frontmatter_entries: list[dict[str, typing.Any]]
    question_type: str
    choices: list[str]
    answer: str | None
    user_comment: str | None
    user_comment_editable: bool
    thread: bool
    thread_broken: typing.NotRequired[bool]
    answer_editable: typing.NotRequired[bool]
    awaiting_answer: typing.NotRequired[bool]
    question_reason: typing.NotRequired[str | None]
    posts: typing.NotRequired[list[dict[str, object]]]


class BatchResult(typing.TypedDict):
    filenames: list[str]
    mapping: dict[str, str]
    skipped: list[str]
    warnings: list[str]


def _notification_fields(kind: str, body: str, thread: wi_uwi_thread.Thread | None) -> _Notifications:
    if thread is None:
        return (
            {"notify_posts": [], "notice_unreadable": True}
            if kind == wi_constants.WI_TYPE_UWI and wi_uwi_thread.is_thread(body)
            else {}
        )
    return {
        "notify_posts": [post.id for post in thread.notifiable_agent_posts()],
        "question_posts": [post.id for post in thread.posts if post.is_agent and post.kind == wi_uwi_thread.KIND_QUESTION],
        "first_post": thread.posts[0].id,
    }


def _local_isoformat(value: datetime.datetime) -> str:
    try:
        return value.astimezone().isoformat()
    # 無期限の意味で書いた9999年末などは、時差を直すと`datetime`の範囲を出る。  pyfltr: allow-comment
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
    # 画面用の期限は着手可否判定と同じ適用条件で返す。保存値は詳細の`frontmatter_entries`が別に返す。  # pyfltr: allow-comment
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
        "awaiting_observation": _awaiting_observation(kind, state, metadata),
        "cooldown_until": _local_isoformat(cooldown) if cooldown is not None else None,
        "plan": kind == wi_constants.WI_TYPE_AWI and isinstance(metadata.get("plan_file"), str),
        "target_repo": _json_compatible(metadata.get("target_repo")),
        "source": _json_compatible(metadata.get("source")),
        "summary": _summary(body, kind),
        **_notification_fields(kind, body, thread),
        "updated_at": updated_at
        if updated_at is not None
        else datetime.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(),
    }


def _target_branch(metadata: dict[str, typing.Any], repo_id: object, registry: wi_branches.Registry) -> str | None:
    stored = metadata.get(wi_branches.KEY)
    if isinstance(stored, str) and stored:
        return stored
    settings = registry.get(repo_id) if isinstance(repo_id, str) else None
    return settings.default_branch if settings is not None else None


def _branch_field(branch: str | None) -> _Branch:
    return {} if branch is None else {wi_branches.KEY: branch}


def _cooling_down(kind: str | None, state: str, metadata: dict[str, typing.Any], now: datetime.datetime) -> bool:
    until = wi_readiness.applicable_cooldown_until(kind, metadata.get("cooldown_until"))
    return state == wi_constants.WI_STATE_INBOX and until is not None and until > now


def _awaiting_observation(kind: str, state: str, metadata: dict[str, typing.Any]) -> bool:
    if kind != wi_constants.WI_TYPE_AWI or state not in wi_constants.WI_PROCESSABLE_STATES:
        return False
    value = wi_observation_record.of(metadata)
    return value is not None and value.observing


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
    """マッピングの挿入順とキー型を保持したJSON互換のentry列へ変換する。  pyfltr: allow-comment"""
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
def _render_content(text: str) -> str:
    parsed = frontmatter.parse_frontmatter(text)
    if parsed is None:
        return MARKDOWN.render(text)
    metadata, body = parsed
    table = _render_frontmatter_table(metadata)
    return table + MARKDOWN.render(body)


@functools.lru_cache(maxsize=128)
def _render_body(text: str) -> str:
    parsed = frontmatter.parse_frontmatter(text)
    return MARKDOWN.render(text if parsed is None else parsed[1])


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


def read_detail(private_notes: pathlib.Path, path: pathlib.Path | None, filename: str, normalized: str) -> Detail:
    try:
        updated_at = None
        if path is None:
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
            **_branch_field(_target_branch(metadata, metadata.get("target_repo"), wi_branches.registry())),
            "owner": wi_listing.OwnerView().describe(path.name, metadata)
            if state == wi_constants.WI_STATE_PROCESSING
            else None,
        }
        # 再開記録の値は本文の表示と同じ内容なので、メタデータの欄に重ねて出さない。  pyfltr: allow-comment
        metadata = {key: value for key, value in metadata.items() if key != wi_constants.OBSERVATION_KEY}
        display_text = wi_observation_record.for_display(text)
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
                and metadata.get("source") is not None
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
                MARKDOWN.render,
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
            "content": text,
            "content_html": (
                _render_frontmatter_table(metadata) + str(thread_fields["body_html"])
                if thread_fields is not None and "body_html" in thread_fields
                else _render_content(display_text)
            ),
            "body_html": _render_body(display_text),
            "frontmatter_entries": (
                _json_compatible_mapping_entries(metadata) if isinstance(metadata, collections.abc.Mapping) else []
            ),
            "question_type": question_type,
            "choices": choices,
            "answer": _uwi_answer(text, kind or "unknown"),
            "user_comment": extracted_comment,
            "user_comment_editable": comment_editable,
            "thread": False,
            **(thread_fields or {}),
        }
    except FileNotFoundError as error:
        raise FileNotFoundError(filename) from error
