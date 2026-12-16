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


def iso_sort_key(text: object) -> datetime.datetime:
    if isinstance(text, str):
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError:
            pass
        else:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)
    return datetime.datetime.min.replace(tzinfo=datetime.UTC)
