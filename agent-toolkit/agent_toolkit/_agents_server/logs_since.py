from __future__ import annotations

import argparse
import datetime
import re

from agent_toolkit._common.next_action import with_next_action

type Instant = tuple[datetime.datetime, str]
_STAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]+))?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _instant(value: str | None) -> Instant | None:
    match = _STAMP.fullmatch(value or "")
    if match is None:
        return None
    seconds, fraction, offset = match.groups()
    try:
        return datetime.datetime.fromisoformat(seconds + offset), (fraction or "").rstrip("0")
    except ValueError:
        return None


def parse_since(value: str) -> Instant:
    instant = _instant(value)
    if instant is None:
        raise argparse.ArgumentTypeError(
            with_next_action("時刻の形式が不正", "2026-12-19T09:00:00+09:00のように、秒と時差を含めて指定する")
        )
    return instant


def is_later(timestamp: str | None, since: Instant) -> bool:
    instant = _instant(timestamp)
    return instant is not None and instant > since


def is_within(timestamp: str | None, until: Instant) -> bool:
    instant = _instant(timestamp)
    return instant is not None and instant <= until
