from __future__ import annotations

import datetime
import hashlib
import json
import pathlib
import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Literal, NamedTuple

from filelock import FileLock

from agent_toolkit._common import display_time, state_paths
from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._common.markdown_headings import without_literal_blocks

_CLOSED_STATUSES = frozenset({"discarded", "covered", "registered"})
_REVIEW_LABEL = re.compile(r"(?:次回の?|次の)?見直し(?:時刻|予定)?[ \t]*[:：は][ \t]*(.*)")
_QUOTE_ENDS = {"「": "」", "『": "』", "“": "”", "‘": "’", '"': '"', "'": "'"}
_QUOTE_OR_SEPARATOR = re.compile(r"""`+|[「」『』“”‘’"'。;；]""")
_IN_WORD_APOSTROPHE = re.compile(r"(?<=[A-Za-z])['’](?=[A-Za-z])")
_ZONED_ISO = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class _Summary(NamedTuple):
    unprocessed: int
    waiting: int
    earliest: datetime.datetime | None
    unset: int
    ready: int


def _plain_segments(reason: str) -> Iterator[str]:
    quotes: list[str] = []
    for line in without_literal_blocks(reason).splitlines():
        start = 0
        for token in _QUOTE_OR_SEPARATOR.finditer(line):
            char = token[0]
            if char in {"'", "’"} and _IN_WORD_APOSTROPHE.match(line, token.start()):
                continue
            top = quotes[-1] if quotes else ""
            literal = top.startswith(('"', "'", "`"))
            if char == top:
                quotes.pop()
            elif not literal and (char in _QUOTE_ENDS or char.startswith("`")):
                quotes.append(_QUOTE_ENDS.get(char, char))
            elif not quotes and char in "。;；":
                yield line[start : token.start()]
                start = token.end()
        if not quotes:
            yield line[start:]


def zoned_time(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not _ZONED_ISO.fullmatch(value):
        return None
    try:
        return datetime.datetime.fromisoformat(value)
    except ValueError:
        return None


def _review_time(reason: object) -> datetime.datetime | None:
    if not isinstance(reason, str):
        return None
    labelled = [match[1] for segment in _plain_segments(reason) if (match := _REVIEW_LABEL.fullmatch(segment.strip()))]
    return zoned_time(labelled[0]) if len(labelled) == 1 else None


def event_reference(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:#-]{0,159}", value) is not None


def reconsideration(
    decision: Mapping[str, object], now: datetime.datetime
) -> tuple[Literal["ready", "pending", "unset"], datetime.datetime | None]:
    if "reconsideration" not in decision:
        at = _review_time(decision.get("reason"))
    else:
        condition = decision["reconsideration"]
        if not isinstance(condition, dict):
            return "unset", None
        if condition.get("kind") == "event":
            if not event_reference(condition.get("event")):
                return "unset", None
            recorded_at = zoned_time(condition.get("recorded_at"))
            if recorded_at is not None and recorded_at <= now and event_reference(condition.get("evidence")):
                return "ready", None
            return "pending", None
        at = zoned_time(condition.get("at")) if condition.get("kind") == "time" else None
    if at is None:
        return "unset", None
    return ("ready" if at <= now else "pending"), at


def _summarize(records: object, now: datetime.datetime) -> _Summary:
    if not isinstance(records, dict):
        raise ValueError("受付はIDごとのJSONオブジェクトでなければならない")
    unprocessed = waiting = unknown = ready = 0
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
            condition, reconsider = reconsideration(decision, now)
            ready += condition == "ready"
            unknown += condition == "unset"
            if reconsider is not None and (earliest is None or reconsider < earliest):
                earliest = reconsider
        elif status not in _CLOSED_STATUSES:
            raise ValueError("未知の処置の状態")
    return _Summary(unprocessed, waiting, earliest, unknown, ready)


def _load(path: pathlib.Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def capture_unsorted(session: str, lines: Iterable[tuple[str, str]]) -> list[str]:
    path = state_paths.state_dir() / "improvement-intake.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=10):
        records = _load(path)
        if not isinstance(records, dict):
            raise ValueError("受付はIDごとのJSONオブジェクトでなければならない")
        captured_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        identifiers = []
        for line, location in lines:
            identifier = hashlib.sha256(f"{session}\0{line}".encode()).hexdigest()
            identifiers.append(identifier)
            report = {"observation": line, "origin": session, "evidence": location}
            records.setdefault(identifier, {"report": report, "captured_at": captured_at})
        atomic_write(path, json.dumps(records, ensure_ascii=False), fsync=True)
        return identifiers


def unsorted_count() -> int:
    try:
        records = _load(state_paths.state_dir() / "improvement-intake.json")
    except OSError, ValueError, RecursionError:
        return 0
    rows = records.values() if isinstance(records, dict) else ()
    return sum(
        isinstance(row, dict)
        and not row.get("decision")
        and isinstance(report := row.get("report"), dict)
        and "target_repo" not in report
        for row in rows
    )


def ready_conditions(now: float) -> list[str] | None:
    """保留し直した項目を別の契機として見分けるため、IDに再開条件を付ける。 pyfltr: allow-comment(判断の理由)"""
    try:
        records = _load(state_paths.state_dir() / "improvement-intake.json")
    except OSError, ValueError, RecursionError:
        return None
    at = datetime.datetime.fromtimestamp(now, datetime.UTC)
    found = []
    for identifier, row in records.items() if isinstance(records, dict) else ():
        decision = row.get("decision") if isinstance(row, dict) else None
        if not isinstance(decision, dict) or decision.get("status") != "waiting":
            continue
        state, review_at = reconsideration(decision, at)
        if state == "ready":
            condition = decision.get("reconsideration")
            event = condition.get("generation") if isinstance(condition, dict) else None
            found.append(f"{identifier}@{event if review_at is None else review_at.timestamp()}")
    return sorted(found)


def display_line(*, now: float | None = None) -> str:
    try:
        records = _load(state_paths.state_dir() / "improvement-intake.json")
        wall_now = datetime.datetime.now(datetime.UTC) if now is None else datetime.datetime.fromtimestamp(now, datetime.UTC)
        summary = _summarize(records, wall_now)
    except OSError, ValueError, RecursionError:
        return "改善点の受付: 未確認（受付記録を読めないか形式が不正）"
    left = summary.unprocessed + summary.waiting
    parts = [f"未処置・保留 {left}件（処置なし {summary.unprocessed}件、保留 {summary.waiting}件）"]
    if summary.earliest is not None:
        label = "確認できた範囲で最早の見直し時刻" if summary.unset else "最早の見直し時刻"
        parts.append(f"{label}: {display_time.format_display_time_with_offset(summary.earliest)}")
    if summary.waiting:
        parts.append(f"再開可 {summary.ready}件")
    if summary.unset:
        parts.append(f"条件未設定 {summary.unset}件")
    return f"改善点の受付: {'、'.join(parts)}"
