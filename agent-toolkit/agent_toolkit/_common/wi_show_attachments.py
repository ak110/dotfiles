"""`atk wi show`が本文の後に付ける添付一覧の形式。

出力側（`show.py`）と解析側（`batch.py`の`parse_show_batch`、`review_contract.py`の`normalize_wi_original`）が同じ定義を使い、
本文と添付一覧の境界を本文の字面に依らずに決められるようにする。
本文より前にCLIだけが書くエントリ見出しへ添付の件数を付け、解析側はその件数の行と経緯の件数表示を本文の末尾から除く。
pyfltr: allow-comment
"""

import re

COUNT_KEY = "attachments"

HEADING_SUFFIX_PATTERN = rf"(?: {COUNT_KEY}=(?P<attachments>[1-9][0-9]*))?"
"""エントリ見出しの末尾に付く添付の件数。件数は名前付きグループ`attachments`で取り出す。  pyfltr: allow-comment"""

LIST_HEADING = "#### 添付一覧（showが付けた本文外の情報）"

_LINE_RE = re.compile(r"添付: (?P<name>\S+) \((?P<path>[^()]+)\)")


_HISTORY_NOTICE = "経緯: {}件（--historyで表示）"
_HISTORY_NOTICE_RE = re.compile(_HISTORY_NOTICE.format("[1-9][0-9]*"))


def history_notice(count: int) -> str:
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
    """見出しの件数が示す、本文の後の添付一覧（見出し1行と添付の行）を除いた行を返す。

    本文の末尾に同じ形の行を著者が書いていても、除くのは件数の分だけにする。形が合わなければ`None`を返す。
    pyfltr: allow-comment
    """
    if lines and _HISTORY_NOTICE_RE.fullmatch(lines[-1]):
        lines = lines[:-1]
    tail = lines[-(count + 1) :]
    if len(tail) != count + 1 or not is_list_block(tail):
        return None
    return lines[: -(count + 1)]
