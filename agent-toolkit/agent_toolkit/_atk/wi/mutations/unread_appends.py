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
_COMMIT = re.compile(rf"[0-9a-f]{{{_ID_LENGTH},40}}")


@dataclasses.dataclass(frozen=True)
class Append:
    commit: str
    saved_at: str
    text: str


def commit_id(value: str) -> str:
    if _COMMIT.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(f"保存を断った時に示された追記のIDを指定する: {value}")
    return value


def missing(notes: pathlib.Path, path: pathlib.Path, *, current: str, draft: str, dropped: list[str]) -> list[Append]:
    """本文を最後に置き換えた保存の後の追記のうち、原稿に残っていないものを古い順に返す。
    期限だけの保存や画面のユーザーコメントの保存も同じ件名で残るため、本文が変わったかは内容で見る。
    見出しと、追記の前からある行は、追記を知らない原稿にもあるので数えない。半分以上が無ければ残っていないとみなす
    （2026年12月の2,679回の置き換えでは118回が当たり、1行でも無ければ断る形では165回だった）。
    pyfltr: allow-comment(判断の理由)
    """
    saves = _saves(notes, path)
    if not any(subject == APPEND_COMMIT for _, _, subject, _, _ in saves):
        return []
    texts = _contents(notes, sorted({oid for *_, old, new in saves for oid in (old, new)}))
    present, kept = set(_significant(_body(current))), set(_significant(_body(draft)))
    result = []
    for commit, seconds, subject, old, new in saves:
        before, after = _body(texts[old]), _body(texts[new])
        if subject == EDIT_COMMIT:
            if _significant(before) != _significant(after):
                break
            continue
        added = [line for line in _inserted(before, after) if not line.strip() or line.strip() in present]
        lines = [line for line in _significant(added) if line not in set(_significant(before))]
        lines = [line for line in lines if not line.startswith("#")] or lines
        if not lines or sum(line not in kept for line in lines) * 2 < len(lines):
            continue
        if not any(commit.startswith(value) for value in dropped):
            saved_at = datetime.datetime.fromtimestamp(int(seconds)).astimezone().isoformat()
            result.append(Append(commit[:_ID_LENGTH], saved_at, "\n".join(added).strip("\n")))
    return result[::-1]


def _saves(notes: pathlib.Path, path: pathlib.Path) -> list[tuple[str, str, str, str, str]]:
    paths = [path.relative_to(notes).as_posix(), *(f"{state}/{path.name}" for state in WI_STATES)]
    log = git.output(
        ["log", "--raw", "--no-abbrev", "--no-renames", "--format=%x01%H %ct %s", "HEAD", "--", *dict.fromkeys(paths)], notes
    )
    result = []
    for record in log.split("\x01")[1:]:
        header, *changes = record.splitlines()
        commit, seconds, subject = header.split(" ", 2)
        if subject in (APPEND_COMMIT, EDIT_COMMIT):
            for line in changes:
                if line.startswith(":"):
                    _old_mode, _new_mode, old, new, _rest = line.split(maxsplit=4)
                    result.append((commit, seconds, subject, old, new))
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
