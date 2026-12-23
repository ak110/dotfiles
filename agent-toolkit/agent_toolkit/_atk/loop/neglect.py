"""進められるのに担当がいないWIの、担当がいなかった時間と、枠待ちの時間を積む。  pyfltr: allow-comment

積むのは観測した状態だけとし、始められる時間の見込みは計算しない。保護が見込みより早く解けた時に、解けた時から数えるためである。
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection
from typing import TypedDict

THRESHOLD_SECONDS = 6 * 3600
"""放置と知らせるまでの、担当がいない時間の合計。  pyfltr: allow-comment"""
_GAP_LIMIT_SECONDS = 90 * 60
"""観測の間隔がこれを超えた区間は積まない。スーパーバイザーの停止と終了待ちの間は、始められたとは言えないためである。

pyfltr: allow-comment
"""


class Item(TypedDict):
    idle: float
    """新しい作業を始められたのに、担当がいなかった秒数。  pyfltr: allow-comment"""
    quota: float
    """利用枠のために新しい作業を始められなかった秒数。  pyfltr: allow-comment"""


class Observation(TypedDict):
    at: float
    startable: bool | None
    """新しい作業を始められる候補があるか。判定できなければNone。  pyfltr: allow-comment"""
    names: list[str]


class History(TypedDict):
    at: float
    startable: bool | None
    entries: dict[str, Item]


def advance(previous: History | None, observation: Observation) -> History:
    """前回と今回の両方で担当がいなかったWIにだけ、その間の時間を足す。観測から外れたWIは0に戻る。  pyfltr: allow-comment"""
    now, startable = observation["at"], observation["startable"]
    entries: dict[str, Item] = {name: {"idle": 0.0, "quota": 0.0} for name in observation["names"]}
    if previous is not None and previous["at"] <= now:
        elapsed = now - previous["at"]
        states = (previous["startable"], startable)
        for name, item in entries.items():
            if (older := previous["entries"].get(name)) is None:
                continue
            item.update(older)
            if elapsed <= _GAP_LIMIT_SECONDS and None not in states:
                item["idle" if all(states) else "quota"] += elapsed
    return {"at": now, "startable": startable, "entries": entries}


@dataclasses.dataclass(frozen=True)
class Summary:
    neglected: tuple[tuple[str, int], ...]
    """放置されたWIの名前と、担当がいなかった秒数。長い順。  pyfltr: allow-comment"""
    waiting: int
    """利用枠のために始められないWIの件数。  pyfltr: allow-comment"""
    longest_wait: int
    startable: bool | None


def summarize(history: History) -> Summary:
    entries = history["entries"]
    over = [(name, int(item["idle"])) for name, item in entries.items() if item["idle"] >= THRESHOLD_SECONDS]
    waits = [int(item["quota"]) for item in entries.values()] if history["startable"] is False else []
    return Summary(
        tuple(sorted(over, key=lambda row: (-row[1], row[0]))), len(waits), max(waits, default=0), history["startable"]
    )


class NeglectedRow(TypedDict):
    filename: str
    idle_seconds: int


class View(TypedDict):
    """`snapshot --json`の値。  pyfltr: allow-comment"""

    threshold_seconds: int
    neglected: list[NeglectedRow]
    quota_waiting: int
    quota_longest_seconds: int
    startable: bool | None


def from_json(view: View | None) -> Summary | None:
    if view is None:
        return None
    rows = tuple((row["filename"], row["idle_seconds"]) for row in view["neglected"])
    return Summary(rows, view["quota_waiting"], view["quota_longest_seconds"], view["startable"])


def _hours(seconds: int) -> str:
    return f"{seconds / 3600:.1f}時間"


def names_text(rows: Collection[tuple[str, int]]) -> str:
    return "、".join(f"{name}（{_hours(seconds)}）" for name, seconds in rows)


def line(summary: Summary | None) -> str:
    """`status`・`snapshot`の行。  pyfltr: allow-comment"""
    hours = THRESHOLD_SECONDS // 3600
    if summary is None:
        return f"{hours}時間以上放置されたWI: 未確認"
    rows = summary.neglected
    text = f"{hours}時間以上放置されたWI: {len(rows)}件" + (f"（{names_text(rows)}）" if rows else "")
    if summary.waiting:
        text += f"、枠待ち {summary.waiting}件、最長 {_hours(summary.longest_wait)}"
    elif summary.startable is None:
        text += "（新しい作業を始められるかを判定できず、今回の時間は数えていない）"
    return text


def as_json(summary: Summary | None) -> View | None:
    if summary is None:
        return None
    return {
        "threshold_seconds": THRESHOLD_SECONDS,
        "neglected": [{"filename": name, "idle_seconds": seconds} for name, seconds in summary.neglected],
        "quota_waiting": summary.waiting,
        "quota_longest_seconds": summary.longest_wait,
        "startable": summary.startable,
    }
