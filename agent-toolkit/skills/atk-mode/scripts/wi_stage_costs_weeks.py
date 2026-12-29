"""月曜から始まる週ごとに、費用と品質を過去と並べる。

毎日の比較は急な増加だけを示し、少しずつ進む悪化と、改善が止まったことが見えない。
どの週も同じ記録から毎回計算し直すため、後から見つかった不備も過去の週に入る。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import datetime
import pathlib
from typing import Any

from wi_stage_costs_daily import Span, adoptions_by_day, money
from wi_stage_costs_quality import quality_rows
from wi_stage_costs_size import size_rows

WEEKS_KIND = "wi-stage-costs-weeks"

type _Week = tuple[str, list[datetime.date]]


def weeks_until(last: datetime.date, count: int) -> list[_Week]:
    """`last`を含む週までの、古い順の`count`週。最後の週は`last`までの日だけを持つ。 pyfltr: allow-comment(判断の理由)"""
    monday = last - datetime.timedelta(days=last.weekday())
    found = []
    for back in reversed(range(count)):
        start = monday - datetime.timedelta(weeks=back)
        days = [day for offset in range(7) if (day := start + datetime.timedelta(days=offset)) <= last]
        partial = "" if len(days) == 7 else f"（{last:%m-%d}まで）"
        found.append((f"{start:%Y-%m-%d}{partial}", days))
    return found


def totals_by_day(days: dict[str, Any], weeks: list[_Week]) -> dict[str, Any]:
    """日ごとの合計だけ。別の場所へ引数で渡せる大きさに収める。 pyfltr: allow-comment(判断の理由)"""
    totals = {}
    for _, week in weeks:
        for day in week:
            if saved := days.get(day.isoformat()):
                usd: collections.Counter[str] = collections.Counter()
                for _role, _model, kind, value, _count in saved["cells"]:
                    usd[kind] += value
                cells = [["", "", kind, round(value, 2), 0] for kind, value in usd.items()]
                totals[day.isoformat()] = {"cells": cells, "missing": saved["missing"]}
    return totals


def weekly_tables(
    places: dict[str, dict[str, Any]],
    processed: list[dict[str, Any]],
    wi_dir: pathlib.Path,
    weeks: list[_Week],
    excluded: dict[str, str],
) -> list[str]:
    adopted = adoptions_by_day(processed, wi_dir)
    lines = [
        "## 週ごとの費用と品質（月曜から）",
        "",
        f"費用の場所: {'、'.join(sorted(places))}。採用1件あたりのドル（通常と余り枠は、それぞれの採用で割る）。"
        "会話の全部でなく、process-loopの担当とオーケストレーターの費用である。",
    ]
    if excluded:
        reasons = "、".join(f"{host}（{reason}）" for host, reason in sorted(excluded.items()))
        lines += ["", f"1件あたりの費用は不明。費用を含めていない場所がある: {reasons}"]
    lines += [
        "",
        "| 週 | 通常のWI | 余り枠のWI | 全部 | 平日の通常のWI | 平日の全部 | 全部の場所の費用がある日 | 費用を読めない会話 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, days in weeks:
        whole = Span(list(places.values()), adopted, days)
        weekday = Span(list(places.values()), adopted, [day for day in days if day.weekday() < 5])
        values = [whole.per_adopted(kind, "合計") for kind in ("normal", "surplus", "all")]
        values += [weekday.per_adopted(kind, "合計") for kind in ("normal", "all")]
        if excluded:
            values = [None] * len(values)
        missing = sum(place[day]["missing"] for place in places.values() for day in whole.days)
        lines.append(f"| {label} | {' | '.join(map(money, values))} | {len(whole.days)}/{len(days)} | {missing} |")
    lines += [
        "",
        "費用は、全部の場所の記録がある日だけを、その日の採用で割る。日数の違う週は、そのまま比べない。",
        *quality_rows(wi_dir, processed, weeks),
        *size_rows(wi_dir, processed, weeks),
    ]
    return lines
