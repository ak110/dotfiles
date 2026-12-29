"""採用の種別の内訳と、採用の後に確かめた不備を、費用の比較と同じ期間で並べる。

不具合の修正が増えると採用も増え、1件の費用だけが下がる。件数・費用と品質は1つの数字にまとめない。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import datetime
import pathlib
import subprocess
from typing import Any

from agent_toolkit._atk import review_quality_sources
from agent_toolkit._atk.wi.constants import SURPLUS_SOURCE
from agent_toolkit._common import review_quality
from wi_stage_costs_daily import compared_days, header_of, start_of

_CHANNELS: dict[review_quality.Channel, str] = {
    "conversation": "対話",
    "awi-comment": "AWIのコメント",
    "uwi-answer": "UWIの回答",
}


def defects_by_day(wi_dir: pathlib.Path, names: dict[datetime.date, set[str]]) -> dict[datetime.date, review_quality.Summary]:
    saved = review_quality_sources.reports(wi_dir)
    found = {}
    for day, cohort in names.items():
        since, until = start_of(day), start_of(day + datetime.timedelta(days=1))
        filtered, excluded = review_quality_sources.filter_saved_batches(wi_dir, saved, since=since, until=until)
        found[day] = review_quality.summarize(filtered, since, until, cohort=cohort, filtered_unknowns=excluded)
    return found


def quality_table(wi_dir: pathlib.Path, processed: list[dict[str, Any]], last: datetime.date) -> list[str]:
    week, weekdays = compared_days(last)
    return quality_rows(wi_dir, processed, [("この日", [last]), ("前の7日", week), ("前の4週の同じ曜日", weekdays)])


def quality_rows(
    wi_dir: pathlib.Path, processed: list[dict[str, Any]], periods: list[tuple[str, list[datetime.date]]]
) -> list[str]:
    names: dict[datetime.date, set[str]] = {day: set() for _, days in periods for day in days}
    for wi in processed:
        if wi["counted"] and (day := wi["at"].astimezone().date()) in names:
            names[day].add(wi["name"])
    failure = None
    try:
        summaries = defects_by_day(wi_dir, names)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        summaries, failure = {}, f"不備の記録を読めない: {error}"
    lines = [
        "",
        "| 期間 | 採用 | 不具合の修正 | うち余り枠を除く | 要望 | 種別なし | 採用の後に不備を確認 | 未確定の判定 | 観測が欠けた日 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for label, days in periods:
        adopted = [name for day in days for name in names[day]]
        headers = [header_of(wi_dir, name) or {} for name in adopted]
        kinds = collections.Counter(header.get("kind") for header in headers)
        bugs, features = kinds["bug"], kinds["feature"]
        needed_bugs = sum(header.get("kind") == "bug" and header.get("source") != SURPLUS_SOURCE for header in headers)
        share = f"（{bugs / len(adopted):.0%}）" if adopted else ""
        cells = [f"{len(adopted)}", f"{bugs}{share}", f"{needed_bugs}", f"{features}", f"{len(adopted) - bugs - features}"]
        if summaries:
            rows = [summaries[day] for day in days]
            defects = sum(row["incomplete_in_adopted"] or 0 for row in rows)
            rate = f"（{defects / len(adopted):.1%}以上）" if adopted else ""
            missing = [
                f"{name}{count}日"
                for channel, name in _CHANNELS.items()
                if (count := sum(not row["coverage"][channel] for row in rows))
            ]
            if gaps := sum(bool(row["gaps"] or row["incomplete_rate_gaps"]) for row in rows):
                missing.append(f"記録に欠けの記載{gaps}日")
            unknown = sum(row["incomplete_rate_unknown"] for row in rows)
            cells += [f"{defects}{rate}", f"{unknown}", "・".join(missing) or "なし"]
        else:
            cells += ["不明"] * 3
        lines.append(f"| {label} | {' | '.join(cells)} |")
    lines += [
        "",
        "不備は確認済みの下限で、新しい日ほど見つかるまでの日数が短く、少なく出る。未確定か観測の欠けがある期間どうしで、"
        "率の増減を品質の変化とみなさない。",
    ]
    return [*lines, *([failure] if failure else [])]
