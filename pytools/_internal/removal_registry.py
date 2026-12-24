"""`git blame`の日付は最終変更日のため登録日に使わない。 pyfltr: allow-comment(判断の理由)"""

import calendar
import dataclasses
import datetime
from collections.abc import Iterable, Mapping
from typing import Protocol

RETENTION_MONTHS = 6
NOTICE_DAYS = 14


class HasRegistered(Protocol):
    @property
    def registered(self) -> datetime.date: ...


@dataclasses.dataclass(frozen=True)
class Registered[T]:
    value: T
    registered: datetime.date


def values[T](entries: Iterable[Registered[T]]) -> tuple[T, ...]:
    return tuple(entry.value for entry in entries)


def expiry_date(registered: datetime.date, months: int = RETENTION_MONTHS) -> datetime.date:
    month_index = registered.month - 1 + months
    year = registered.year + month_index // 12
    month = month_index % 12 + 1
    day = min(registered.day, calendar.monthrange(year, month)[1])
    return datetime.date(year, month, day)


def is_expired(entry: HasRegistered, today: datetime.date) -> bool:
    return today > expiry_date(entry.registered)


def is_due(entry: HasRegistered, today: datetime.date, notice_days: int = NOTICE_DAYS) -> bool:
    return today >= expiry_date(entry.registered) - datetime.timedelta(days=notice_days)


def due_report(
    tables: Mapping[str, Iterable[HasRegistered]], today: datetime.date, notice_days: int = NOTICE_DAYS
) -> list[str]:
    lines: list[str] = []
    for table_name, entries in tables.items():
        for entry in entries:
            if not is_due(entry, today, notice_days):
                continue
            expiry = expiry_date(entry.registered)
            state = "の期限を過ぎた" if is_expired(entry, today) else "が近い"
            lines.append(
                f"{table_name}: {entry!r} は登録日 {entry.registered} から{RETENTION_MONTHS}か月の期限"
                f" {expiry} {state}ため、表から外してください"
            )
    return lines
