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
from agent_toolkit._git import command as git

EDIT_COMMIT = "chore: edit wi item"
_ID_LENGTH = 10
_TITLE_LENGTH = 40
_ENTRY = re.compile(r"\d{4}/\d{2}/[^/]+\.md")
_RESULT_HEADING = "## 処理結果"
_ID = re.compile(rf"[0-9a-f]{{{_ID_LENGTH},40}}")


@dataclasses.dataclass(frozen=True)
class Append:
    id: str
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


def append_id(value: str) -> str:
    if _ID.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(f"保存を断った時に示された追記のIDを指定する: {value}")
    return value


def find(notes: pathlib.Path, path: pathlib.Path, *, current: str, draft: str, dropped: list[str]) -> Found:
    """投入か本文を最後に置き換えた保存の後に届いた行のうち、原稿に残っていないものを古い順に返す。
    追記は、コミットの件名でなく本文に足された行から拾う。保存を拒まれた追記は未コミットのまま残るか別の件名で確定し、
    載せ直しで合成できなかった追記は後のコミットに入るためである。
    本文を変えない保存は別の件名にしているが、以前のバージョンは置き換えと同じ件名で残すため、本文が変わったかも見る。
    作成とコミットの時刻が違う置き換えは、別のホストの追記を見ずに保存した後で載せ直されたものなので、起点にしない。
    見出しと、前からある行は、追記を知らない原稿にもあるので数えない。半分以上が無ければ残っていないとみなす。
    pyfltr: allow-comment(判断の理由)
    """
    saves = _saves(notes, path)
    if not saves:
        return Found([], [], dropped)
    texts = _contents(notes, sorted({save.blob for save in saves}))
    working = git.output(["hash-object", "--", path.relative_to(notes).as_posix()], notes)
    if working != saves[0].blob:
        saves.insert(0, _Save(working, str(int(path.stat().st_mtime)), replaces=False, replayed=False))
        texts[working] = current
    found = Found([], [], [value for value in dropped if not any(save.blob.startswith(value) for save in saves)])
    present, kept = set(_significant(_body(current))), set(_significant(_body(draft)))
    for save, older in itertools.pairwise(saves):
        before, after = _body(texts[older.blob]), _body(texts[save.blob])
        if save.replaces:
            if not save.replayed and _significant(before) != _significant(after):
                break
            continue
        inserted = _inserted(before, after)
        added = [line for line in inserted if not line.strip() or line.strip() in present]
        lines = [line for line in _significant(inserted) if line not in set(_significant(before))]
        lines = [line for line in lines if not line.startswith("#")] or lines
        lines = [line for line in lines if line in present and line != _RESULT_HEADING]
        lost = [line for line in lines if line not in kept]
        if not lost or any(save.blob.startswith(value) for value in dropped):
            continue
        saved_at = datetime.datetime.fromtimestamp(int(save.authored)).astimezone().isoformat()
        append = Append(save.blob[:_ID_LENGTH], saved_at, _shown(added), lost)
        (found.missing if len(lost) * 2 >= len(lines) else found.partial).insert(0, append)
    return found


def same_body(left: str, right: str) -> bool:
    return _significant(_body(left)) == _significant(_body(right))


def _shown(added: list[str]) -> str:
    """追記の保存が足した見出しは、追記した人の文ではないので除く。 pyfltr: allow-comment(判断の理由)"""
    text = "\n".join(added).strip("\n")
    return text.removeprefix(_RESULT_HEADING + "\n").strip("\n")


@dataclasses.dataclass(frozen=True)
class _Save:
    blob: str
    authored: str
    replaces: bool
    replayed: bool


def _has_no_commit(notes: pathlib.Path) -> bool:
    """refが壊れている時を、まだコミットがない時と取り違えないよう、ブランチのrefが無いことを確かめる。
    `rev-parse --verify`は、空か壊れたrefにも、refが無い時と同じ終了コード1を返す。
    pyfltr: allow-comment(外部制約)
    """
    if not any((directory / ".git").exists() for directory in (notes, *notes.parents)):
        return True
    branch = git.run(["symbolic-ref", "--quiet", "HEAD"], notes, capture_output=True, text=True)
    if branch.returncode:
        return False
    return git.run(["show-ref", "--exists", branch.stdout.strip()], notes, capture_output=True).returncode == 2


def _saves(notes: pathlib.Path, path: pathlib.Path) -> list[_Save]:
    """1件の置き換えは1つのWIだけを変える。同じ件名でほかのWIも変わったコミットは、載せ直しで先の変更をまとめて含む。
    pyfltr: allow-comment(判断の理由)
    """
    paths = {path.relative_to(notes).as_posix(), *(f"{state}/{path.name}" for state in WI_STATES)}
    log = git.run(
        ["log", "--raw", "--full-diff", "--no-abbrev", "--no-renames", "--format=%x01%at %ct %s", "HEAD", "--", *sorted(paths)],
        notes,
        capture_output=True,
        text=True,
    )
    if log.returncode:
        if _has_no_commit(notes):
            return []
        log.check_returncode()
    result = []
    for record in log.stdout.split("\x01")[1:]:
        header, *changes = record.splitlines()
        authored, committed, subject = header.split(" ", 2)
        blobs = {name: change.split()[3] for change, _, name in (line.partition("\t") for line in changes) if name}
        entries = [name for name in blobs if name in paths or _ENTRY.fullmatch(name)]
        for name in paths & blobs.keys():
            if blobs[name].strip("0"):
                replaces = subject == EDIT_COMMIT and len(entries) == 1
                result.append(_Save(blobs[name], authored, replaces, replayed=authored != committed))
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
