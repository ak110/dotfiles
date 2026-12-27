"""前に見たコミットからの差分だけを読む。全てのWIを毎回読むと、点検のたびに1万件を超えるファイルを開く。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import pathlib
import subprocess
from typing import NamedTuple

from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import constants, frontmatter, provisional, user_comment
from agent_toolkit._git import command as git

INTERVENE = "intervene"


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


def head(notes: pathlib.Path) -> str:
    return git.output(["rev-parse", "--verify", "HEAD"], notes)


def find(notes: pathlib.Path, before: str, after: str) -> list[Found]:
    changed = git.output(["diff", "--no-renames", "--name-only", before, after, "--", "20*/*/*.md"], notes).splitlines()
    texts = _contents(notes, [f"{revision}:{path}" for path in changed for revision in (before, after)])
    found = []
    for path, old, new in zip(changed, map(_entry, texts[::2]), map(_entry, texts[1::2]), strict=True):
        if new is None or not _responsible(new.repo):
            continue
        commented = bool(new.comment) and (old is None or old.comment != new.comment)
        if (commented and _open(new)) or (_unread(new) and (old is None or not old.written)):
            found.append(Found(pathlib.PurePosixPath(path).name, new.repo, commented))
    return found


def waiting(notes: pathlib.Path, name: str, *, commented: bool) -> bool:
    """届ける前に、着手・詳細化・終了で読む必要がなくなったものを除く。 pyfltr: allow-comment(判断の理由)"""
    # 作業ツリーのファイルは、裏の同期が置き換える間だけ無くなり、知らせを消してしまう。 pyfltr: allow-comment(判断の理由)
    try:
        entry = _entry(_contents(notes, [f"HEAD:{name[:4]}/{name[4:6]}/{name}"])[0])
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
        meta.get("source") in (*provisional.USER_SOURCES, INTERVENE),
        constants.is_detailed(meta),
        comment,
    )


def _contents(notes: pathlib.Path, names: list[str]) -> list[str | None]:
    if not names:
        return []
    data = git.run(["cat-file", "--batch"], notes, check=True, capture_output=True, input="\n".join(names).encode()).stdout
    texts: list[str | None] = []
    for _name in names:
        header, _, data = data.partition(b"\n")
        fields = header.split()
        if len(fields) != 3 or not fields[2].isdigit():
            texts.append(None)
            continue
        size = int(fields[2])
        texts.append(data[:size].decode("utf-8", errors="replace"))
        data = data[size + 1 :]
    return texts
