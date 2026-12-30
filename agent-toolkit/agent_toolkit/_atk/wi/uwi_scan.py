import pathlib
import typing
from collections.abc import Mapping

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._atk.wi.constants import (
    QUESTION_TYPE_REPORT,
    WI_NEXT_STEP_KEY,
    WI_NEXT_STEP_MISSING_KEY,
    WI_PROCESSABLE_STATES,
    WI_STATE_PROCESSING,
    WI_TYPE_UWI,
    normalized_wi_type,
)
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_state_of, iter_entry_paths
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import remote as _git_remote

_ANSWER_HEADING = "\n## 回答\n"
REPLY_ORIGIN = "発話の元: WI "


class ActiveUwi(typing.NamedTuple):
    filename: str
    answered: bool
    submitter_session: str | None = None


class ActiveUwiScan(typing.NamedTuple):
    entries: list[ActiveUwi]
    complete: bool


def is_report(text: str) -> bool:
    parsed = parse_frontmatter(text)
    if parsed is None or parsed[0].get("question_type") != QUESTION_TYPE_REPORT:
        return False
    body = _thread_body(text)
    thread = uwi_thread.parse_or_none(body) if body is not None else None
    return thread is None or thread.latest_question_index() is None


def answer_label(text: str) -> str:
    if is_report(text):
        return "report"
    return "answered" if is_uwi_answered(text) else "unanswered"


def is_uwi_answered(text: str) -> bool:
    body = _thread_body(text)
    if body is not None:
        thread = uwi_thread.parse_or_none(body)
        return thread is not None and thread.answered()
    return _legacy_answered(text)


def has_pending_user_post(text: str) -> bool:
    body = _thread_body(text)
    if body is not None:
        thread = uwi_thread.parse_or_none(body)
        return thread is not None and bool(thread.pending_user_posts())
    return _legacy_answered(text)


def reply_unfinished(state: str, metadata: Mapping[str, object], text: str) -> bool:
    """受け取りだけを返して担当が止まると、最後の投稿では答え終えたように見えるため、着手の状態と、担当が
    止まって戻した印で判定する。伝言やWIへの受け取りの報告には、ユーザーの投稿がない。 pyfltr: allow-comment(判断の理由)
    """
    returned = WI_NEXT_STEP_MISSING_KEY in metadata or WI_NEXT_STEP_KEY in metadata
    return (state == WI_STATE_PROCESSING or returned) and (is_report(text) or is_uwi_answered(text))


def only_choices_pending(text: str) -> bool:
    body = _thread_body(text)
    thread = uwi_thread.parse_or_none(body) if body is not None else None
    if thread is None or not (pending := thread.pending_user_posts()):
        return False
    index = thread.latest_question_index()
    choices = () if index is None else thread.posts[index].choices
    return {post.body.strip() for post in pending} <= {choice.label for choice in choices}


def is_thread_text(text: str) -> bool:
    return _thread_body(text) is not None


def has_user_post(text: str) -> bool:
    body = _thread_body(text)
    if body is not None:
        thread = uwi_thread.parse_or_none(body)
        return thread is not None and thread.has_user_post()
    return _legacy_answered(text)


def has_final_post(text: str) -> bool:
    """最初の投稿が報告のUWIは、閉じずに出しただけのものを含むため、2つ目から後を見る。 pyfltr: allow-comment(判断の理由)"""
    body = _thread_body(text)
    thread = uwi_thread.parse_or_none(body) if body is not None else None
    return thread is not None and any(
        post.kind in (uwi_thread.KIND_CLOSING, uwi_thread.KIND_REPORT) for post in thread.posts[1:]
    )


def pending_delivery_key(filename: str, text: str) -> str | None:
    body = _thread_body(text)
    if body is not None:
        thread = uwi_thread.parse_or_none(body)
        pending = thread.pending_user_posts() if thread is not None else ()
        return uwi_thread.delivery_key(filename, pending[-1]) if pending else None
    return filename if _legacy_answered(text) else None


def _thread_body(text: str) -> str | None:
    if not uwi_thread.is_thread(text):
        return None
    body = uwi_thread.body_of(text)
    return body if uwi_thread.is_thread(body) else None


def _legacy_answered(text: str) -> bool:
    idx = text.find(_ANSWER_HEADING)
    if idx < 0:
        return False
    body = text[idx + len(_ANSWER_HEADING) :]
    next_h2 = body.find("\n## ")
    if next_h2 >= 0:
        body = body[:next_h2]
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        return True
    return False


def private_notes_root() -> pathlib.Path | None:
    root = _private_notes.default_private_notes()
    return root if root.is_dir() else None


def scan_active_uwis(root: pathlib.Path, target_repo: str) -> ActiveUwiScan:
    found: list[ActiveUwi] = []
    complete = True
    resolver_cache: dict[str, str | None] = {}
    canonical_target = _git_remote.canonical_repo(target_repo, resolver_cache)
    try:
        paths = list(iter_entry_paths(root))
    except OSError:
        return ActiveUwiScan(entries=[], complete=False)
    for path in paths:
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8")
            except OSError, UnicodeDecodeError:
                complete = False
                continue
            parsed = parse_frontmatter(text)
            if parsed is None:
                complete = False
                continue
            frontmatter, _body = parsed
            try:
                state = entry_state_of(path, text)
            except ActionableError:
                complete = False
                continue
            if state not in WI_PROCESSABLE_STATES:
                continue
            entry_type = normalized_wi_type(frontmatter.get("type"))
            entry_repo = frontmatter.get("target_repo")
            if entry_type is None or not isinstance(entry_repo, str):
                complete = False
                continue
            if entry_type != WI_TYPE_UWI or is_report(text):
                continue
            if canonical_target is None or _git_remote.canonical_repo(entry_repo, resolver_cache) != canonical_target:
                continue
            raw_submitter = frontmatter.get("submitter_session")
            found.append(
                ActiveUwi(
                    filename=path.name,
                    answered=is_uwi_answered(text),
                    submitter_session=raw_submitter if isinstance(raw_submitter, str) else None,
                )
            )
    return ActiveUwiScan(entries=found, complete=complete)
