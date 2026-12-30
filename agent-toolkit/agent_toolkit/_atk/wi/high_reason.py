"""`priority: high`を付けた担当に、急ぐ理由の区分を1行で書かせる。
条件の文だけでは、登録時の32件のうち13件以上に、負荷や速度の対策など条件外の`high`が付いた（2026年12月30日の集計）。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import constants

LABEL = "highの理由"
KINDS = ("期限", "停止", "喪失", "ユーザーの指定")
GUIDE = "agent-toolkit:manage-wi/references/wi-fields.md「優先度」"

_LINE = re.compile(rf"^[ \t*+`-]*{LABEL}[*`]*[:：][ \t*`]*(?:{'|'.join(KINDS)})[^\w\n]*\w", re.MULTILINE)


def written(body: str) -> bool:
    return _LINE.search(body) is not None


def warn(name: str, data: Mapping[str, object], body: str, *, previous: Mapping[str, object] | None = None) -> None:
    if constants.priority_of(data) != "high" or written(body):
        return
    if previous is not None and constants.priority_of(previous) == "high":
        return
    outcome.report_warning(
        f"{name}: `priority: high`の理由の区分が本文にない",
        next_action=(
            f"数時間の遅れで起きる害が次に当たれば、本文に`{LABEL}: <{'か'.join(KINDS)}>（期日、止まっている操作と時刻、"
            "失われるデータ、発話のどれか）`の行を書く。"
            "遅いだけのもの、改善、再発防止、費用・速度・負荷の対策など、当たらなければ"
            f"`atk wi edit`の原稿に`priority: normal`を書いて戻す（{GUIDE}）"
        ),
    )
