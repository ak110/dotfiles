"""`atk serve`自身のログファイルの書き込みと、`atk serve logs`での読み取り。

systemdのjournalがない環境（Windowsなど）でも、画面を閉じた後にエラーの時刻と内容を読み返せるようにする。
pyfltr: allow-comment
"""

from __future__ import annotations

import datetime
import logging
import pathlib
import re
import time
from collections.abc import Iterator
from typing import NamedTuple

from agent_toolkit._common import log_files, state_paths
from agent_toolkit._common.file_lock import acquire_lock, release_lock

FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3
"""1世代の上限と、現行ファイルのほかに残す世代数。

2026-12-23のeuryaleの24時間分は約80KB（journalの本文）だった。
エラーが続いて20倍に増えても、残した3世代だけで約4日分を読み返せる。
pyfltr: allow-comment
"""
TAIL_LINES = 100
"""開始日時を指定しない表示の行数。journalで表示する時（`-n 100`）と同じにする。  pyfltr: allow-comment"""
_FOLLOW_SECONDS = 0.5

_HEADER = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}),([0-9]{3}) \S+ ([A-Z]+) ")
_SEVERITIES = {"CRITICAL": 2, "ERROR": 3, "WARNING": 4, "INFO": 6, "DEBUG": 7}
_PRIORITIES = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")

_UNITS = {
    1e-6: "us usec",
    1e-3: "ms msec",
    1.0: "s sec second seconds",
    60.0: "m min minute minutes",
    3600.0: "h hr hour hours",
    86400.0: "d day days",
    604800.0: "w week weeks",
    2629800.0: "M month months",
    31557600.0: "y year years",
}
_UNIT_SECONDS = {name: seconds for seconds, names in _UNITS.items() for name in names.split()}
_SPAN = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)")
_SINCE_ERROR = "2026-12-23 09:00、09:00、today、yesterday、-1h、'30 min ago'のいずれかの形で指定する"


def path() -> pathlib.Path:
    return state_paths.state_dir() / "serve" / "atk-serve.log"


def open_handler() -> log_files.LogFileHandler:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    handler = log_files.LogFileHandler(target, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8")
    handler.setFormatter(logging.Formatter(FORMAT))
    return handler


def parse_priority(value: str) -> tuple[int, int]:
    """journalctlの`--priority`と同じく、1つなら指定より重い範囲、`a..b`ならその範囲を返す。  pyfltr: allow-comment"""

    def number(name: str) -> int:
        if name in _PRIORITIES:
            return _PRIORITIES.index(name)
        if len(name) == 1 and name in "01234567":
            return int(name)
        raise ValueError(f"--priorityの値を解釈できない: {value}")

    first, separator, last = value.partition("..")
    if not separator:
        return 0, number(first)
    low, high = sorted((number(first), number(last)))
    return low, high


def parse_since(value: str, now: datetime.datetime) -> datetime.datetime:
    """journalctlの`--since`の書式を、ログの時刻と同じ現地時刻で返す。  pyfltr: allow-comment"""
    text = value.strip()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    named = {
        "now": now,
        "today": midnight,
        "yesterday": midnight - datetime.timedelta(days=1),
        "tomorrow": midnight + datetime.timedelta(days=1),
    }
    if text in named:
        return named[text]
    try:
        if text.startswith("@"):
            return datetime.datetime.fromtimestamp(float(text[1:]))
        if text.startswith(("-", "+")):
            span = _parse_span(text[1:])
            return now - span if text.startswith("-") else now + span
        if text.endswith(" ago"):
            return now - _parse_span(text.removesuffix(" ago"))
        if re.match(r"[0-9]{1,2}:", text):
            clock = datetime.time.fromisoformat(text.zfill(len(text) + (text.index(":") == 1)))
            return datetime.datetime.combine(now.date(), clock)
        text = re.sub(r"\s*(?:UTC|Z)$", "+00:00", text)
        parsed = datetime.datetime.fromisoformat(re.sub(r"\s+(?=[+-][0-9]{2}:?[0-9]{2}$)", "", text))
        return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo is not None else parsed
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError(f"--sinceの日時を解釈できない: {value}。{_SINCE_ERROR}") from error


def _parse_span(text: str) -> datetime.timedelta:
    position, seconds = 0, 0.0
    text = text.strip()
    while position < len(text):
        match = _SPAN.match(text, position)
        if match is None or (match[2] and match[2] not in _UNIT_SECONDS):
            raise ValueError(text)
        seconds += float(match[1]) * _UNIT_SECONDS[match[2] or "s"]
        position = match.end()
    if not position:
        raise ValueError(text)
    return datetime.timedelta(seconds=seconds)


class _Cursor(NamedTuple):
    inode: int
    offset: int


def _read_new(target: pathlib.Path, cursor: _Cursor | None) -> tuple[str, _Cursor | None]:
    """`cursor`の続きを古い世代から順に読む。読む間だけ開き、Windowsでも世代の切り替えを妨げない。  pyfltr: allow-comment"""
    if not target.exists():
        return "", cursor
    with log_files.lock_path(target).open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            generations = [*(pathlib.Path(f"{target}.{number}") for number in range(BACKUP_COUNT, 0, -1)), target]
            found = [(item, item.stat()) for item in generations if item.exists()]
            start = next((index for index, (_, stat) in enumerate(found) if cursor and stat.st_ino == cursor.inode), None)
            data = b""
            for index, (item, _stat) in enumerate(found[start or 0 :]):
                with item.open("rb") as stream:
                    if cursor is not None and start is not None and index == 0:
                        stream.seek(cursor.offset)
                    data += stream.read()
            if found:
                cursor = _Cursor(found[-1][1].st_ino, found[-1][1].st_size)
        finally:
            release_lock(lock)
    return data.decode("utf-8", errors="replace"), cursor


def _select(text: str, since: datetime.datetime | None, priority: tuple[int, int]) -> Iterator[str]:
    """条件に合う行を返す。見出しのない行（例外の詳細など）は、直前の記録の続きとして扱う。  pyfltr: allow-comment"""
    selected = since is None and priority[0] <= _SEVERITIES["INFO"] <= priority[1]
    for line in text.replace("\r\n", "\n").removesuffix("\n").split("\n") if text else ():
        if (match := _HEADER.match(line)) is not None:
            stamp = datetime.datetime.fromisoformat(f"{match[1]}.{match[2]}")
            severity = _SEVERITIES.get(match[3], _SEVERITIES["INFO"])
            selected = (since is None or stamp >= since) and priority[0] <= severity <= priority[1]
        if selected:
            yield line


def show(*, follow: bool = False, since: str | None = None, priority: str | None = None) -> None:
    """引数を解釈できなければ`ValueError`、ファイルを読めなければ`OSError`を送出する。  pyfltr: allow-comment"""
    start = parse_since(since, datetime.datetime.now()) if since else None
    severities = parse_priority(priority) if priority else (0, 7)
    target = path()
    if not target.exists():
        raise FileNotFoundError(f"ログファイルがない: {target}")
    text, cursor = _read_new(target, None)
    lines = list(_select(text, start, severities))
    for line in lines if start is not None else lines[-TAIL_LINES:]:
        print(line)
    while follow:
        time.sleep(_FOLLOW_SECONDS)
        text, cursor = _read_new(target, cursor)
        for line in _select(text, start, severities):
            print(line, flush=True)
