"""前に見たコミットからの差分だけを読む。全てのWIを毎回読むと、点検のたびに1万件を超えるファイルを開く。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import datetime
import pathlib
import subprocess
from typing import NamedTuple

from agent_toolkit._atk import place, publisher
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._atk.wi import (
    constants,
    frontmatter,
    lease_owner,
    provisional,
    user_comment,
    uwi_answers,
    uwi_scan,
    uwi_thread,
)
from agent_toolkit._git import blobs
from agent_toolkit._git import command as git

INTERVENE = "intervene"
DEFERRED_UWI_SECONDS = 300.0
_CLOSED = (constants.WI_STATE_ADOPTED, constants.WI_STATE_REJECTED)


class Found(NamedTuple):
    name: str
    repo: str | None
    commented: bool


class _Entry(NamedTuple):
    state: object
    repo: str | None
    written: bool
    detailed: bool
    comment: str


class Post(NamedTuple):
    name: str
    repo: str
    key: str
    held: bool
    choice_only: bool
    prev_host: str | None = None
    prev_session: str | None = None


class Changes(NamedTuple):
    awis: list[Found]
    posts: list[Post]
    closed: list[str]
    deferred: list[Post] = []


def head(notes: pathlib.Path) -> str:
    return git.output(["rev-parse", "--verify", "HEAD"], notes)


def find(notes: pathlib.Path, before: str, after: str) -> Changes:
    changed = git.output(["diff", "--no-renames", "--name-only", before, after, "--", "20*/*/*.md"], notes).splitlines()
    texts = blobs.read(notes, [f"{revision}:{path}" for path in changed for revision in (before, after)])
    found = Changes([], [], [], [])
    for path, old_text, new_text in zip(changed, texts[::2], texts[1::2], strict=True):
        name = pathlib.PurePosixPath(path).name
        _find_post(notes, name, old_text, new_text, found)
        old, new = _entry(old_text), _entry(new_text)
        if new is None or not _responsible(new.repo):
            continue
        commented = bool(new.comment) and (old is None or old.comment != new.comment)
        if (commented and _open(new)) or (_unread(new) and (old is None or not old.written)):
            found.awis.append(Found(name, new.repo, commented))
    return found


def _read_publisher(repo: str) -> publisher.Publisher | None:
    try:
        return publisher.get_publisher(repo)
    except OSError, ValueError:
        return None


def fallback_responsible(repo: str, last_host: str) -> bool:
    """最後に扱ったホストが止まっているか着手しない時、ほかのホストのうちちょうど1台だけが引き取る。
    公開担当が別のホストなら公開担当の1台だけ、公開担当が未登録・読めないか最後に扱ったホスト自身なら、
    自ホストとremote_hostsからそのホストを除いた先頭1台だけとする。
    pyfltr: allow-comment(判断の理由)
    """
    here_key = place.host_key(place.current().host)
    last_key = place.host_key(last_host)
    if here_key == last_key:
        return False
    pub = _read_publisher(repo)
    if pub is not None and place.host_key(pub.host) != last_key:
        return place.host_key(pub.host) == here_key
    remotes = config_access.remote_hosts()
    hosts = sorted({here_key, *(place.host_key(host) for host in remotes if host)} - {last_key})
    return bool(hosts) and hosts[0] == here_key


def _latest_user_post_at(text: str) -> datetime.datetime | None:
    parsed = frontmatter.parse_frontmatter(text)
    if parsed is None or not uwi_thread.is_thread(parsed[1]):
        return None
    thread = uwi_thread.parse(parsed[1])
    for post in reversed(thread.posts):
        if post.author == "user" and post.at:
            try:
                at = datetime.datetime.fromisoformat(post.at)
            except ValueError:
                return None
            return at if at.tzinfo is not None else at.replace(tzinfo=datetime.UTC)
    return None


def uwi_claimable_here(
    notes: pathlib.Path, filename: str, repo: str, text: str, *, now: datetime.datetime | None = None
) -> bool:
    """一度閉じた後の未着手UWIは、最後に扱ったホストを優先し、別ホストは猶予の後に引き取り役の1台だけが候補に出す。
    pyfltr: allow-comment(判断の理由)
    """
    prev, was_closed = uwi_answers.delegate_history(notes, filename)
    if not (was_closed or uwi_scan.has_final_post(text)):
        return True
    if prev is None:
        return True
    if place.host_key(prev.host) == place.host_key(place.current().host):
        return True
    if not fallback_responsible(repo, prev.host):
        return False
    posted_at = _latest_user_post_at(text)
    if posted_at is None:
        return True
    current_time = now if now is not None else datetime.datetime.now(datetime.UTC)
    return (current_time - posted_at).total_seconds() >= DEFERRED_UWI_SECONDS


def still_unclaimed(notes: pathlib.Path, name: str, key: str) -> bool:
    """保留したUWIの返信が、猶予の経過後もまだ未着手のまま残っているかを確かめる。 pyfltr: allow-comment(判断の理由)"""
    text = blobs.read(notes, [f"HEAD:{name[:4]}/{name[4:6]}/{name}"])[0]
    parsed = frontmatter.parse_frontmatter(text) if text is not None else None
    if text is None or parsed is None or parsed[0].get("type") != constants.WI_TYPE_UWI:
        return False
    if parsed[0].get("state") != constants.WI_STATE_INBOX:
        return False
    return uwi_scan.pending_delivery_key(name, text) == key


def _find_post(notes: pathlib.Path, name: str, old: str | None, new: str | None, found: Changes) -> None:
    """投入元の記録があり、一度も閉じていない`inbox`のUWIは、投入した場所の監視（`uwi_watch`）が知らせる。
    一度閉じた後の返信は、最後に扱った担当のホストが優先して知らせ、ほかのホストは猶予の後に1台だけ引き取る。
    pyfltr: allow-comment(判断の理由)
    """
    parsed = frontmatter.parse_frontmatter(new) if new is not None else None
    if new is None or parsed is None or parsed[0].get("type") != constants.WI_TYPE_UWI:
        return
    meta = parsed[0]
    state, repo = meta.get("state"), meta.get("target_repo")
    if state in _CLOSED:
        found.closed.append(name)
        return
    if not isinstance(repo, str) or not uwi_scan.is_thread_text(new):
        return
    key = uwi_scan.pending_delivery_key(name, new)
    before = (frontmatter.parse_frontmatter(old) or ({}, ""))[0] if old is not None else {}
    # 別の場所の担当が返事をせずに戻すと、その場所が知らせていないことがある。 pyfltr: allow-comment(判断の理由)
    released = state == constants.WI_STATE_INBOX and lease_owner.held_elsewhere(_processing(before))
    if key is None or (old is not None and not released and key == uwi_scan.pending_delivery_key(name, old)):
        return
    processing = _processing(meta)
    prev = uwi_answers.last_delegate_handler(notes, name)
    prev_host = prev.host if prev is not None else None
    prev_session = prev.session if prev is not None else None
    held, choice_only = uwi_answers.owned_by_delegate(processing), uwi_scan.only_choices_pending(new)
    post = Post(name, repo, key, held, choice_only, prev_host=prev_host, prev_session=prev_session)
    if processing:
        if lease_owner.holder_of(meta) is not None and not lease_owner.held_elsewhere(meta):
            found.posts.append(post)
        return
    if state != constants.WI_STATE_INBOX:
        return
    unwatched = "submitter_session" not in meta or before.get("state") in _CLOSED or uwi_scan.has_final_post(new)
    if not unwatched:
        return
    if prev is not None and not released:
        if place.host_key(prev.host) == place.host_key(place.current().host):
            found.posts.append(post)
        elif fallback_responsible(repo, prev.host):
            found.deferred.append(post)
    elif _responsible(repo):
        found.posts.append(post)


def _processing(meta: dict) -> dict:
    return meta if meta.get("state") == constants.WI_STATE_PROCESSING else {}


def waiting(notes: pathlib.Path, name: str, *, commented: bool) -> bool:
    """届ける前に、着手・詳細化・終了で読む必要がなくなったものを除く。 pyfltr: allow-comment(判断の理由)"""
    # 作業ツリーのファイルは、裏の同期が置き換える間だけ無くなり、知らせを消してしまう。 pyfltr: allow-comment(判断の理由)
    try:
        entry = _entry(blobs.read(notes, [f"HEAD:{name[:4]}/{name[4:6]}/{name}"])[0])
    except OSError, RuntimeError, subprocess.SubprocessError:
        return True
    return entry is not None and (_open(entry) if commented else _unread(entry))


def _open(entry: _Entry) -> bool:
    return entry.state in (constants.WI_STATE_INBOX, constants.WI_STATE_PROCESSING)


def _unread(entry: _Entry) -> bool:
    return entry.state == constants.WI_STATE_INBOX and entry.written and not entry.detailed


def _responsible(repo: str | None) -> bool:
    """公開担当を確かめられない時は、誰も読まないままにしないよう、見つけた場所が起こす。
    2か所が起こしても、返事は報告用UWIの行で1つになる。 pyfltr: allow-comment(判断の理由)
    """
    if repo is None:
        return True
    try:
        return publication_scope.responsible(repo)
    except OSError, ValueError:
        return True


def _entry(text: str | None) -> _Entry | None:
    parsed = frontmatter.parse_frontmatter(text) if text is not None else None
    if text is None or parsed is None or parsed[0].get("type") != constants.WI_TYPE_AWI:
        return None
    meta = parsed[0]
    try:
        comment = user_comment.extract_user_comment(text) or ""
    except user_comment.UserCommentError:
        comment = text
    return _Entry(
        meta.get("state"),
        repo if isinstance(repo := meta.get("target_repo"), str) and repo else None,
        meta.get("source") in (*provisional.REPLY_SOURCES, INTERVENE),
        constants.is_detailed(meta),
        comment,
    )
