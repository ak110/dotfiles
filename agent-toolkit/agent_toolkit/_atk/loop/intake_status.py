from __future__ import annotations

import datetime
import json
import pathlib
import re
from typing import NamedTuple

from agent_toolkit._common import state_paths

_CLOSED_STATUSES = frozenset({"discarded", "covered", "registered"})
_REVIEW_LABEL = re.compile(r"(?:次回の?|次の)?見直し(?:時刻|予定)?[ \t]*[:：は][ \t]*(.*)")
_REVIEW_SEGMENT = re.compile(r"[。;；\r\n]")
_QUOTE_OR_CODE = re.compile(r"""[「」『』“”‘’`"']|^[ \t]*(?:>|~~~)""", flags=re.MULTILINE)
_ZONED_ISO = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class _Summary(NamedTuple):
    unprocessed: int
    waiting: int
    earliest: datetime.datetime | None
    unknown_review_times: int


def _review_time(reason: object) -> datetime.datetime | None:
    if not isinstance(reason, str) or _QUOTE_OR_CODE.search(reason):
        return None
    labelled = [match[1] for segment in _REVIEW_SEGMENT.split(reason) if (match := _REVIEW_LABEL.fullmatch(segment.strip()))]
    if len(labelled) != 1 or not _ZONED_ISO.fullmatch(labelled[0]):
        return None
    try:
        return datetime.datetime.fromisoformat(labelled[0])
    except ValueError:
        return None


def _summarize(records: object) -> _Summary:
    if not isinstance(records, dict):
        raise ValueError("受付はIDごとのJSONオブジェクトでなければならない")
    unprocessed = waiting = unknown = 0
    earliest: datetime.datetime | None = None
    for row in records.values():
        if not isinstance(row, dict):
            raise ValueError("受付の項目はJSONオブジェクトでなければならない")
        decision = row.get("decision")
        if decision is None or decision == {}:
            unprocessed += 1
            continue
        if not isinstance(decision, dict) or not isinstance(status := decision.get("status"), str):
            raise ValueError("処置の状態を確認できない")
        if status == "waiting":
            waiting += 1
            if (reconsider := _review_time(decision.get("reason"))) is None:
                unknown += 1
            elif earliest is None or reconsider < earliest:
                earliest = reconsider
        elif status not in _CLOSED_STATUSES:
            raise ValueError("未知の処置の状態")
    return _Summary(unprocessed, waiting, earliest, unknown)


def _load(path: pathlib.Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def display_line() -> str:
    try:
        records = _load(state_paths.state_dir() / "improvement-intake.json")
        summary = _summarize(records)
    except OSError, ValueError, RecursionError:
        return "改善点の受付: 未確認（受付記録を読めないか形式が不正）"
    left = summary.unprocessed + summary.waiting
    parts = [f"未処置・保留 {left}件（処置なし {summary.unprocessed}件、保留 {summary.waiting}件）"]
    if summary.earliest is not None:
        label = "確認できた範囲で最早の見直し時刻" if summary.unknown_review_times else "最早の見直し時刻"
        parts.append(f"{label}: {summary.earliest.isoformat(sep=' ')}")
    if summary.unknown_review_times:
        parts.append(f"見直し時刻未確認 {summary.unknown_review_times}件")
    return f"改善点の受付: {'、'.join(parts)}"
