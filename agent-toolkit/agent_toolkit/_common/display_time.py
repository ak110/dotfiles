from __future__ import annotations

import datetime
import math

_WEEKDAYS = ("月", "火", "水", "木", "金", "土", "日")


def format_display_time(
    value: float | datetime.datetime | None,
    *,
    seconds: bool = False,
    weekday: bool = False,
    tz: datetime.tzinfo | None = None,
    unknown: str = "不明",
) -> str:
    if value is None:
        return unknown
    if isinstance(value, datetime.datetime):
        moment = value.astimezone(tz)
    else:
        if not math.isfinite(value):
            return unknown
        moment = datetime.datetime.fromtimestamp(value, tz=tz) if tz is not None else datetime.datetime.fromtimestamp(value)
    date = moment.strftime("%Y-%m-%d")
    if weekday:
        date += f"({_WEEKDAYS[moment.weekday()]})"
    clock = moment.strftime("%H:%M:%S" if seconds else "%H:%M")
    return f"{date} {clock}"


def format_display_time_with_offset(value: datetime.datetime) -> str:
    return value.isoformat(sep=" ") if value.utcoffset() is not None else "不明"


def format_display_iso(text: str, *, seconds: bool = False, unknown: str = "不明") -> str:
    try:
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text or unknown
    return format_display_time(parsed, seconds=seconds)


def local_iso(text: str) -> str:
    try:
        moment = datetime.datetime.fromisoformat(text)
    except ValueError:
        return text
    return moment.astimezone().isoformat() if moment.tzinfo is not None else text


def _parse_iso(value: object) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_aware(value: object) -> datetime.datetime | None:
    """時差付きのISO 8601だけを受け取る。  pyfltr: allow-comment"""
    parsed = _parse_iso(value)
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def parse_or_utc(value: object) -> datetime.datetime | None:
    """時差のないISO 8601をUTCとみなす。  pyfltr: allow-comment"""
    parsed = _parse_iso(value)
    return parsed.replace(tzinfo=datetime.UTC) if parsed is not None and parsed.tzinfo is None else parsed


def iso_sort_key(text: object) -> datetime.datetime:
    return parse_or_utc(text) or datetime.datetime.min.replace(tzinfo=datetime.UTC)
