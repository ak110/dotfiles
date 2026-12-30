"""出力側（`show.py`）と解析側（`batch.py`の`parse_show_batch`、`wi_originals.py`の`normalize_wi_original`）が同じ定義を
使い、本文と添付一覧の境界を本文の字面に依らずに決められるようにする。 pyfltr: allow-comment(連動先)
"""

import re

COUNT_KEY = "attachments"

HEADING_SUFFIX_PATTERN = rf"(?: {COUNT_KEY}=(?P<attachments>[1-9][0-9]*))?"

LIST_HEADING = "#### 添付一覧（showが付けた本文外の情報）"

_LINE_RE = re.compile(r"添付: (?P<name>\S+) \((?P<path>.+)\)")


_HISTORY_NOTICE = "経緯: {}件（--historyで表示。--fullとは別に実行）"
_HISTORY_NOTICE_RE = re.compile(r"経緯: [1-9][0-9]*件（--historyで表示(?:。--fullとは別に実行)?）")


def history_notice(count: int, *, full: bool) -> str:
    if full:
        return f"経緯: {count}件（--historyで表示）"
    return _HISTORY_NOTICE.format(count)


def heading_suffix(count: int) -> str:
    return f" {COUNT_KEY}={count}" if count else ""


def list_lines(entries: list[tuple[str, str]]) -> list[str]:
    if not entries:
        return []
    return [LIST_HEADING, *(f"添付: {name} ({path})" for name, path in entries)]


def is_list_block(lines: list[str]) -> bool:
    return len(lines) >= 2 and lines[0] == LIST_HEADING and all(_LINE_RE.fullmatch(line) is not None for line in lines[1:])


def without_list(lines: list[str], count: int) -> list[str] | None:
    if lines and _HISTORY_NOTICE_RE.fullmatch(lines[-1]):
        lines = lines[:-1]
    tail = lines[-(count + 1) :]
    if len(tail) != count + 1 or not is_list_block(tail):
        return None
    return lines[: -(count + 1)]
