import pathlib
import typing

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._atk.wi.constants import QUESTION_TYPE_REPORT, WI_PROCESSABLE_STATES, WI_TYPE_UWI, normalized_wi_type
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_state_of, iter_entry_paths
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import remote as _git_remote

_ANSWER_HEADING = "\n## 回答\n"
"""UWI本文の回答節を示す見出し。`add`が投入時に付与する。"""


class ActiveUwi(typing.NamedTuple):
    filename: str
    answered: bool
    submitter_session: str | None = None
    """投入したセッションの識別子。frontmatterの`submitter_session`が文字列でない場合は`None`。"""


class ActiveUwiScan(typing.NamedTuple):
    entries: list[ActiveUwi]
    complete: bool


def is_report(text: str) -> bool:
    """回答を求めない報告（`question_type: report`）かを返す。

    報告は回答の有無の判定と未回答の集計から外す。
    スレッド形式で返信の後にエージェントが聞き直した報告は、問いを持つため質問と同じく扱う。
    pyfltr: allow-comment
    """
    parsed = parse_frontmatter(text)
    if parsed is None or parsed[0].get("question_type") != QUESTION_TYPE_REPORT:
        return False
    body = _thread_body(text)
    thread = uwi_thread.parse_or_none(body) if body is not None else None
    return thread is None or thread.latest_question_index() is None


def answer_label(text: str) -> str:
    """一覧と詳細の見出しに付けるUWIの回答の区分（`report`・`answered`・`unanswered`）を返す。  pyfltr: allow-comment"""
    if is_report(text):
        return "report"
    return "answered" if is_uwi_answered(text) else "unanswered"


def is_uwi_answered(text: str) -> bool:
    """回答待ちでないUWIかを返す（依存の`blocked`、`--answered`、未回答の通知の判定）。

    スレッド形式では、最新のエージェントの問いの後にユーザーの投稿があれば回答済みとする（問いのない報告は返信の有無）。
    標識はあるのに解析できないスレッドは未回答として扱う。
    pyfltr: allow-comment
    """
    body = _thread_body(text)
    if body is not None:
        thread = uwi_thread.parse_or_none(body)
        return thread is not None and thread.answered()
    return _legacy_answered(text)


def has_pending_user_post(text: str) -> bool:
    """未処理のユーザー投稿があるUWIかを返す（処理候補への取り込みと、回答到着の通知の判定）。

    スレッド形式では最後のエージェントの投稿より後のユーザーの投稿、旧形式では回答済みかで判定する。
    pyfltr: allow-comment
    """
    body = _thread_body(text)
    if body is not None:
        thread = uwi_thread.parse_or_none(body)
        return thread is not None and bool(thread.pending_user_posts())
    return _legacy_answered(text)


def is_thread_text(text: str) -> bool:
    """スレッド形式のUWIの全文かを返す。  pyfltr: allow-comment"""
    return _thread_body(text) is not None


def has_user_post(text: str) -> bool:
    """ユーザーの投稿（旧形式では回答）を含むUWIかを返す。  pyfltr: allow-comment"""
    body = _thread_body(text)
    if body is not None:
        thread = uwi_thread.parse_or_none(body)
        return thread is not None and thread.has_user_post()
    return _legacy_answered(text)


def pending_delivery_key(filename: str, text: str) -> str | None:
    """届けていない未処理のユーザー投稿を表す鍵を返す。なければ`None`。

    スレッド形式は最新の未処理のユーザー投稿ごとに`<ファイル名>#<投稿ID>`、旧形式は回答済みならファイル名とする。
    pyfltr: allow-comment
    """
    body = _thread_body(text)
    if body is not None:
        thread = uwi_thread.parse_or_none(body)
        pending = thread.pending_user_posts() if thread is not None else ()
        return uwi_thread.delivery_key(filename, pending[-1]) if pending else None
    return filename if _legacy_answered(text) else None


def _thread_body(text: str) -> str | None:
    """スレッド形式なら本文を返す。標識のない旧形式ではfrontmatterを解析し直さない。  pyfltr: allow-comment"""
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
    """WI保存ディレクトリのrootを返す。解決できない場合はNoneを返す。

    環境変数`AGENT_TOOLKIT_PRIVATE_NOTES`を優先する。未設定時はCLIと同じ順序で
    `~/private-notes`、platformdirsのユーザーデータディレクトリを参照する。
    """
    root = _private_notes.default_private_notes()
    return root if root.is_dir() else None


def scan_active_uwis(root: pathlib.Path, target_repo: str) -> ActiveUwiScan:
    """指定リポジトリのactive状態UWIを走査して回答状態とともに返す。  pyfltr: allow-comment

    回答を求めない報告は回答を待つ対象にならないため含めない。

    ディレクトリ列挙、ファイル読み取り、frontmatter解析のいずれかが失敗した場合は
    `complete=False`を返す。呼び出し側は不完全な走査結果で状態を更新してはならない。
    """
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
