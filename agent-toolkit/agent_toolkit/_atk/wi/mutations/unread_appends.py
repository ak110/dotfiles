from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import io
import itertools
import pathlib
import re

from agent_toolkit._atk.wi import frontmatter, user_comment
from agent_toolkit._atk.wi.legacy import WI_STATES
from agent_toolkit._atk.wi.mutations.entry_edit import APPEND_COMMIT, EDIT_COMMIT
from agent_toolkit._git import command as git

_ID_LENGTH = 10
_TITLE_LENGTH = 40
_RESULT_HEADING = "## 処理結果"
_COMMIT = re.compile(rf"[0-9a-f]{{{_ID_LENGTH},40}}")


@dataclasses.dataclass(frozen=True)
class Append:
    commit: str
    saved_at: str
    text: str
    lost: list[str]

    @property
    def title(self) -> str:
        lines = _significant(self.text.split("\n"))
        title = next((line.lstrip("# ") for line in lines if line.startswith("#")), lines[0])
        return title if len(title) <= _TITLE_LENGTH else f"{title[:_TITLE_LENGTH]}…"


@dataclasses.dataclass(frozen=True)
class Found:
    missing: list[Append]
    partial: list[Append]
    unknown: list[str]


def commit_id(value: str) -> str:
    if _COMMIT.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(f"保存を断った時に示された追記のIDを指定する: {value}")
    return value


def find(notes: pathlib.Path, path: pathlib.Path, *, current: str, draft: str, dropped: list[str]) -> Found:
    """投入か本文を最後に置き換えた保存の後に届いた追記のうち、原稿に残っていないものを古い順に返す。
    期限だけの保存や画面のユーザーコメントの保存も同じ件名で残るため、本文が変わったかは内容で見る。
    作成とコミットの時刻が違う置き換えは、別のホストの追記を見ずに保存した後で載せ直されたかもしれないので、起点にしない
    （載せ直しでは必ず違う。載せ直していない保存も秒をまたぐと違うが、残っている追記を消す時に1回余分に示すだけで済む）。
    見出しと、追記の前からある行は、追記を知らない原稿にもあるので数えない。半分以上が無ければ残っていないとみなす
    （2026年12月の2,679回の置き換えでは118回が当たり、1行でも無ければ断る形では165回だった）。
    pyfltr: allow-comment(判断の理由)
    """
    saves = _saves(notes, path)
    commits = [save.commit for save in saves if save.subject == APPEND_COMMIT]
    found = Found([], [], [value for value in dropped if not any(commit.startswith(value) for commit in commits)])
    if not commits:
        return found
    texts = _contents(notes, sorted({oid for save in saves for oid in (save.old, save.new)}))
    present, kept = set(_significant(_body(current))), set(_significant(_body(draft)))
    for save in saves:
        before, after = _body(texts[save.old]), _body(texts[save.new])
        if save.subject == EDIT_COMMIT:
            if save.authored == save.committed and _significant(before) != _significant(after):
                break
            continue
        added = [line for line in _inserted(before, after) if not line.strip() or line.strip() in present]
        lines = [line for line in _significant(added) if line not in set(_significant(before))]
        lines = [line for line in lines if not line.startswith("#")] or lines
        lost = [line for line in lines if line not in kept]
        if not lost or any(save.commit.startswith(value) for value in dropped):
            continue
        saved_at = datetime.datetime.fromtimestamp(int(save.authored)).astimezone().isoformat()
        append = Append(save.commit[:_ID_LENGTH], saved_at, _shown(added), lost)
        (found.missing if len(lost) * 2 >= len(lines) else found.partial).insert(0, append)
    return found


def _shown(added: list[str]) -> str:
    """追記の保存が足した見出しは、追記した人の文ではないので除く。 pyfltr: allow-comment(判断の理由)"""
    text = "\n".join(added).strip("\n")
    return text.removeprefix(_RESULT_HEADING + "\n").strip("\n")


@dataclasses.dataclass(frozen=True)
class _Save:
    commit: str
    authored: str
    committed: str
    subject: str
    old: str
    new: str


def _saves(notes: pathlib.Path, path: pathlib.Path) -> list[_Save]:
    paths = [path.relative_to(notes).as_posix(), *(f"{state}/{path.name}" for state in WI_STATES)]
    log = git.output(
        ["log", "--raw", "--no-abbrev", "--no-renames", "--format=%x01%H %at %ct %s", "HEAD", "--", *dict.fromkeys(paths)],
        notes,
    )
    result = []
    for record in log.split("\x01")[1:]:
        header, *changes = record.splitlines()
        commit, authored, committed, subject = header.split(" ", 3)
        if subject in (APPEND_COMMIT, EDIT_COMMIT):
            for line in changes:
                if line.startswith(":"):
                    _old_mode, _new_mode, old, new, _rest = line.split(maxsplit=4)
                    result.append(_Save(commit, authored, committed, subject, old, new))
    return result


def _contents(notes: pathlib.Path, oids: list[str]) -> dict[str, str]:
    request = "".join(f"{oid}\n" for oid in oids).encode()
    stream = io.BytesIO(git.run(["cat-file", "--batch"], notes, check=True, capture_output=True, input=request).stdout)
    result = {}
    for oid in oids:
        header = stream.readline().split()
        result[oid] = ""
        if len(header) == 3:
            result[oid] = stream.read(int(header[2])).decode("utf-8", errors="replace")
            stream.read(1)
    return result


def _body(text: str) -> list[str]:
    with contextlib.suppress(user_comment.UserCommentError):
        text, _comment = user_comment.split_before_user_comment(text)
    text = frontmatter.normalize_newlines(text)
    parsed = frontmatter.parse_frontmatter(text)
    return (text if parsed is None else parsed[1]).split("\n")


def _significant(lines: list[str]) -> list[str]:
    return [line.strip() for line in lines if line.strip()]


def _inserted(before: list[str], after: list[str]) -> list[str]:
    start = _shared(before, after)
    return after[start : len(after) - _shared(before[start:][::-1], after[start:][::-1])]


def _shared(left: list[str], right: list[str]) -> int:
    return sum(1 for _ in itertools.takewhile(lambda pair: pair[0] == pair[1], zip(left, right, strict=False)))
