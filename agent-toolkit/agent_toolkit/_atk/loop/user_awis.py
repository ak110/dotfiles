"""前に見たコミットからの差分だけを読む。全てのWIを毎回読むと、点検のたびに1万件を超えるファイルを開く。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import pathlib
import subprocess
from typing import NamedTuple

from agent_toolkit._atk import place
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._atk.wi import constants, frontmatter, lease_owner, provisional, user_comment, uwi_answers, uwi_scan
from agent_toolkit._git import blobs
from agent_toolkit._git import command as git

INTERVENE = "intervene"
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


def _fallback_responsible(repo: str, last_host: str) -> bool:
    """最後に扱ったホストが止まっているか着手しない時、ほかのホストのうち1台だけが引き取る。
    公開担当が別のホストなら公開担当、公開担当が最後に扱ったホスト自身なら、自ホストとremote_hostsからそのホストを除いた先頭1台とする。
    pyfltr: allow-comment(判断の理由)
    """
    here = place.current().host
    if here == last_host:
        return False
    if _responsible(repo):
        return True
    try:
        remotes = config_access.remote_hosts()
    except OSError, ValueError:
        remotes = ()
    hosts = sorted({here, *(host.split("@")[-1] for host in remotes if host)} - {last_host})
    return bool(hosts) and hosts[0] == here


def still_unclaimed(notes: pathlib.Path, name: str, key: str) -> bool:
    """保留したUWIの返信が、猶予の経過後もまだ未着手のまま残っているかを確かめる。 pyfltr: allow-comment(判断の理由)"""
    try:
        text = blobs.read(notes, [f"HEAD:{name[:4]}/{name[4:6]}/{name}"])[0]
    except OSError, RuntimeError, subprocess.SubprocessError:
        return False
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
        if prev.host == place.current().host:
            found.posts.append(post)
        elif _fallback_responsible(repo, prev.host):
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
