"""採用の種別の内訳と、採用から同じ日数の間に付いた不備を、費用の比較と同じ期間で並べる。

不具合の修正が増えると採用も増え、1件の費用だけが下がる。件数・費用と品質は1つの数字にまとめない。
不備は、不具合のAWIに原因を調べた担当が書いた2行（`agent_toolkit/_atk/wi/defect_origin.py`）から数える。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import datetime
import pathlib
import re
from collections.abc import Iterable
from typing import Any, NamedTuple

from agent_toolkit._atk.wi import defect_origin, frontmatter
from agent_toolkit._atk.wi.constants import SURPLUS_SOURCE
from wi_stage_costs_daily import compared_days, header_of

TRACKED_DAYS = (3, 7)
"""新しい採用ほど不備が見つかるまでの日数が短いので、どの期間も採用から同じ日数で切る。 pyfltr: allow-comment(判断の理由)"""
_SEPARATE_SOURCES = frozenset({SURPLUS_SOURCE, "session-review", "periodic-operations", "alert-monitor"})
"""点検を増やした週に率が上がらないよう、率に入れない登録元。 pyfltr: allow-comment(判断の理由)"""
_NAME = re.compile(r"\d{8}-\d{6}-\d{3}\.md")


class Defect(NamedTuple):
    at: datetime.datetime
    origin: defect_origin.Origin
    separate: bool


def _registered_at(name: str) -> datetime.datetime:
    return datetime.datetime.strptime(name[:15], "%Y%m%d-%H%M%S").astimezone()


def read_defects(wi_dir: pathlib.Path, since: datetime.date) -> list[Defect]:
    found = []
    for path in sorted(wi_dir.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")):
        if not _NAME.fullmatch(path.name) or path.name[:8] < f"{since:%Y%m%d}":
            continue
        data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
        if data.get("type") == "uwi" or data.get("state") == "rejected" or not defect_origin.expected(data, body):
            continue
        found.append(Defect(_registered_at(path.name), defect_origin.read(body), data.get("source") in _SEPARATE_SOURCES))
    return found


def _rate(adopted: dict[str, datetime.datetime], defects: list[Defect], days: int, now: datetime.datetime) -> tuple[str, str]:
    """率と、見つかり方ごとの件数。追跡を終えた採用だけを母数にする。 pyfltr: allow-comment(判断の理由)"""
    span = datetime.timedelta(days=days)
    tracked = {name: at for name, at in adopted.items() if at + span <= now}
    hit: set[str] = set()
    ways: collections.Counter[str] = collections.Counter()
    for defect in defects:
        names = {
            name
            for name in defect.origin.names
            if name in tracked and datetime.timedelta() <= defect.at - tracked[name] <= span
        }
        if names:
            hit |= names
            ways.update(defect.origin.found or {"見つかり方の記入なし"})
    if not tracked:
        return "まだ数えられない", ""
    return f"{len(hit) / len(tracked):.1%}（{len(hit)}/{len(tracked)}）", "・".join(f"{way}{ways[way]}" for way in sorted(ways))


def _recorded(defects: list[Defect], counted: list[Defect], blank: int, last: datetime.date) -> bool:
    """記入を始める前の期間を0%と読ませない。種別のない頃は、不具合の件数も0に見える。 pyfltr: allow-comment(判断の理由)"""
    if counted:
        return blank * 2 <= len(counted)
    return any(defect.origin.written and defect.at.date() <= last for defect in defects)


def defect_rates(
    adopted: dict[str, datetime.datetime], defects: list[Defect], days: Iterable[datetime.date], now: datetime.datetime
) -> list[tuple[str, str]] | None:
    """`TRACKED_DAYS`ごとの率と見つかり方。記入を始める前の期間はNoneを返す。 pyfltr: allow-comment(判断の理由)"""
    period = set(days)
    ordinary = [defect for defect in defects if not defect.separate]
    counted = [defect for defect in ordinary if defect.at.date() in period]
    blank = sum(not defect.origin.written for defect in counted)
    if not _recorded(defects, counted, blank, max(period)):
        return None
    return [_rate(adopted, ordinary, span, now) for span in TRACKED_DAYS]


def ordinary_adoptions(
    wi_dir: pathlib.Path, processed: list[dict[str, Any]], days: Iterable[datetime.date]
) -> dict[str, datetime.datetime]:
    """率の母数にする、平日に採用した余り枠でないAWI。 pyfltr: allow-comment(判断の理由)"""
    weekdays = {day for day in days if day.weekday() < 5}
    return {
        wi["name"]: wi["at"]
        for wi in processed
        if wi["counted"]
        and wi["at"].astimezone().date() in weekdays
        and (header_of(wi_dir, wi["name"]) or {}).get("source") != SURPLUS_SOURCE
    }


def _defect_cells(
    adopted: dict[str, datetime.datetime], defects: list[Defect], days: Iterable[datetime.date], now: datetime.datetime
) -> list[str]:
    period = set(days)
    registered = [defect for defect in defects if defect.at.date() in period]
    counted = [defect for defect in registered if not defect.separate]
    unknown = sum(defect.origin.unknown for defect in counted)
    blank = sum(not defect.origin.written for defect in counted)
    noticed = sum(
        defect.separate
        and not defect.origin.not_defect
        and bool(defect.origin.found & {defect_origin.USER, defect_origin.IN_USE})
        for defect in registered
    )
    rest = [f"不明{unknown}・記入なし{blank}／{len(counted)}", f"{noticed}"]
    if (rates := defect_rates(adopted, defects, period, now)) is None:
        return ["不明"] * (len(TRACKED_DAYS) + 1) + rest
    return [*(rate for rate, _ in rates), rates[0][1] or "なし", *rest]


def quality_table(
    wi_dir: pathlib.Path, processed: list[dict[str, Any]], last: datetime.date, now: datetime.datetime | None = None
) -> list[str]:
    week, weekdays = compared_days(last)
    return quality_rows(wi_dir, processed, [("この日", [last]), ("前の7日", week), ("前の4週の同じ曜日", weekdays)], now)


def quality_rows(
    wi_dir: pathlib.Path,
    processed: list[dict[str, Any]],
    periods: list[tuple[str, list[datetime.date]]],
    now: datetime.datetime | None = None,
) -> list[str]:
    now = now or datetime.datetime.now(datetime.UTC)
    times: dict[datetime.date, dict[str, datetime.datetime]] = {day: {} for _, days in periods for day in days}
    for wi in processed:
        if wi["counted"] and (day := wi["at"].astimezone().date()) in times:
            times[day][wi["name"]] = wi["at"]
    failure = None
    try:
        defects = read_defects(wi_dir, min(times))
    except (OSError, ValueError) as error:
        defects, failure = [], f"不備の記録を読めない: {error}"
    first, second = TRACKED_DAYS
    lines = [
        "",
        "| 期間 | 採用 | 不具合の修正 | うち余り枠を除く | 要望 | 種別なし "
        f"| {first}日以内に不備 | {second}日以内に不備 | {first}日以内の不備の見つかり方 "
        "| 持ち込んだAWIが不明の是正 | 別に数える不備 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
    ]
    for label, days in periods:
        headers = {name: header_of(wi_dir, name) or {} for day in days for name in times[day]}
        kinds = collections.Counter(header.get("kind") for header in headers.values())
        bugs, features = kinds["bug"], kinds["feature"]
        needed_bugs = sum(header.get("kind") == "bug" and header.get("source") != SURPLUS_SOURCE for header in headers.values())
        share = f"（{bugs / len(headers):.0%}）" if headers else ""
        cells = [f"{len(headers)}", f"{bugs}{share}", f"{needed_bugs}", f"{features}", f"{len(headers) - bugs - features}"]
        ordinary = ordinary_adoptions(wi_dir, processed, days)
        cells += ["不明"] * 5 if failure else _defect_cells(ordinary, defects, days, now)
        lines.append(f"| {label} | {' | '.join(cells)} |")
    lines += [
        "",
        "不備の率は、平日に採用した余り枠でないAWIのうち、採用からその日数の間に不備のAWIが付いた割合で、追跡を終えた採用だけで割る。"
        "持ち込んだAWIが分からない是正は入らないため、下限である。不明と記入なしの割合が違う期間どうしで、率の増減を品質の変化とみなさない。",
        "別に数える不備は、余り枠・振り返り・定期点検・警告が登録したもののうち、ユーザーの指摘か使用中に見つかった件数である。",
    ]
    return [*lines, *([failure] if failure else [])]
