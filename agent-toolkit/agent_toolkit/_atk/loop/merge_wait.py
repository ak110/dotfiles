"""未割当のマージ用AWIの観測・経過・通知をそろえる。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import NotRequired, TypedDict

_THRESHOLD_SECONDS = 30 * 60


class Item(TypedDict):
    branch: str
    since: float
    notified: bool


class Observation(TypedDict):
    at: float
    entries: dict[str, str]


class History(TypedDict):
    at: float
    entries: dict[str, Item]
    stale: NotRequired[bool]


@dataclasses.dataclass(frozen=True)
class Summary:
    count: int
    oldest: str | None = None
    seconds: int | None = None


def advance(previous: History | None, observation: Observation) -> History:
    """同じWIが同じブランチで未割当のまま残る間、初回と通知の記録を保つ。  pyfltr: allow-comment

    観測の間隔では打ち切らない。照会の失敗や停止のたびに経過が0へ戻ると、長い待ちを短く表示する。
    """
    now = observation["at"]
    prior = previous["entries"] if previous is not None and previous["at"] <= now else {}
    entries: dict[str, Item] = {}
    for name, branch in observation["entries"].items():
        older = prior.get(name)
        entries[name] = (
            older.copy()
            if older is not None and older["branch"] == branch
            else {"branch": branch, "since": now, "notified": False}
        )
    return {"at": now, "entries": entries}


def failed(previous: History | None) -> History | None:
    """照会に失敗した回の記録。待ちの起点は残し、次に成功するまで前倒しの再確認を止める。  pyfltr: allow-comment"""
    return None if previous is None else {**previous, "stale": True}


def summarize(entries: Mapping[str, str] | None, history: History | None, now: float) -> Summary | None:
    if entries is None:
        return None
    if not entries:
        return Summary(0)
    tracked = (
        {name: row["since"] for name, row in history["entries"].items() if entries.get(name) == row["branch"]}
        if history is not None and history["at"] <= now
        else {}
    )
    if not tracked:
        return Summary(len(entries), min(entries))
    name = min(tracked, key=lambda key: (tracked[key], key))
    return Summary(len(entries), name, int(now - tracked[name]))


def line(summary: Summary | None) -> str:
    if summary is None:
        return "未割当のマージ用AWI: 未確認"
    text = f"未割当のマージ用AWI: {summary.count}件"
    if summary.oldest is None:
        return text
    minutes, seconds = divmod(summary.seconds or 0, 60)
    elapsed = "未観測" if summary.seconds is None else f"{minutes}分{seconds}秒（最初の未割当観測から）"
    return f"{text}、最古 {summary.oldest}、経過 {elapsed}"


def previous_line(history: History | None, now: float) -> str:
    """今回の照会ができない時に示す、前回の観測による行。  pyfltr: allow-comment"""
    entries = None if history is None else {name: row["branch"] for name, row in history["entries"].items()}
    text = line(summarize(entries, history, now))
    return text if entries is None else f"{text}。今回は照会できず、前回の観測による"


def overdue(history: History | None, now: float) -> str | None:
    """最古の待ちが30分を超え、今回の待ちの通知がまだなら名前を返す。  pyfltr: allow-comment"""
    if history is None or history.get("stale") or now < history["at"] or not (entries := history["entries"]):
        return None
    name = min(entries, key=lambda key: (entries[key]["since"], key))
    row = entries[name]
    return name if not row["notified"] and now - row["since"] > _THRESHOLD_SECONDS else None


def notice(history: History) -> str | None:
    """30分を超えた最古の待ちについて、新しい通知を一度だけ作る。  pyfltr: allow-comment"""
    now = history["at"]
    name = overdue(history, now)
    if name is None:
        return None
    entries = history["entries"]
    entries[name]["notified"] = True
    return f"{line(Summary(len(entries), name, int(now - entries[name]['since'])))}。30分を超えた取り込み待ちの割当を判断する。"
