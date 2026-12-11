"""`atk wi show`が本文の後に付ける添付一覧の形式。

出力側（`show.py`）と解析側（`batch.py`の`parse_show_batch`）が同じ定義を使い、
本文と添付一覧の境界を本文の字面に依らずに決められるようにする。
本文より前にCLIだけが書くエントリ見出しへ添付の件数を付け、解析側はその件数の行だけを本文の末尾から除く。
pyfltr: allow-comment
"""

import re

COUNT_KEY = "attachments"

LIST_HEADING = "#### 添付一覧（showが付けた本文外の情報）"

_LINE_RE = re.compile(r"添付: (?P<name>\S+) \((?P<path>[^()]+)\)")


def heading_suffix(count: int) -> str:
    return f" {COUNT_KEY}={count}" if count else ""


def list_lines(entries: list[tuple[str, str]]) -> list[str]:
    if not entries:
        return []
    return [LIST_HEADING, *(f"添付: {name} ({path})" for name, path in entries)]


def is_list_block(lines: list[str]) -> bool:
    return len(lines) >= 2 and lines[0] == LIST_HEADING and all(_LINE_RE.fullmatch(line) is not None for line in lines[1:])
