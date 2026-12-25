from __future__ import annotations

import datetime
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import TypedDict

from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import entry_index
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._common import display_time

WINDOW_HOURS = 48
MINIMUM_COUNT = 5


class LeadTime(TypedDict):
    count: int
    half_hours: float
    ninety_percent_hours: float


def _registered(name: str) -> datetime.datetime | None:
    try:
        return datetime.datetime.strptime(name[:15], "%Y%m%d-%H%M%S").astimezone()
    except ValueError:
        return None


def _within(ordered: Sequence[float], share: float) -> float:
    return round(ordered[math.ceil(len(ordered) * share) - 1], 1)


def measure(entries: Iterable[entry_index.IndexedEntry], now: float) -> dict[str, LeadTime]:
    """登録から採用までの時間を、WIを終えた実績として宛先ごとに数える。

    公開後の確認と、実装を終えてから登録するマージ用AWIは、着手を待つWIの所要を表さないため除く。
    pyfltr: allow-comment(判断の理由)
    """
    until = datetime.datetime.fromtimestamp(now, datetime.UTC)
    since = until - datetime.timedelta(hours=WINDOW_HOURS)
    hours: defaultdict[str, list[float]] = defaultdict(list)
    for row in entries:
        if row.state != wi_constants.WI_STATE_ADOPTED or row.kind != wi_constants.WI_TYPE_AWI:
            continue
        adopted = display_time.parse_aware(row.metadata.get("adopted_at"))
        if adopted is None or not since < adopted <= until:
            continue
        registered = _registered(row.path.name)
        target = row.metadata.get("target_repo")
        if (
            registered is None
            or not isinstance(target, str)
            or wi_frontmatter.is_observation(row.metadata)
            or wi_frontmatter.is_bundle(row.metadata)
        ):
            continue
        hours[target].append(max(0.0, (adopted - registered).total_seconds() / 3600))
    return {
        target: {"count": len(values), "half_hours": _within(values, 0.5), "ninety_percent_hours": _within(values, 0.9)}
        for target, values in sorted((target, sorted(found)) for target, found in hours.items())
        if len(values) >= MINIMUM_COUNT
    }


def line(measured: dict[str, LeadTime] | None) -> str:
    head = f"WIの所要（登録から採用まで、直近{WINDOW_HOURS}時間に採用した分）"
    if measured is None:
        return f"{head}: 取得不能"
    rows = [
        f"{target} 半分は{row['half_hours']}時間以内・9割は{row['ninety_percent_hours']}時間以内（{row['count']}件）"
        for target, row in measured.items()
    ]
    return f"{head}: {'、'.join(rows) or f'{MINIMUM_COUNT}件以上採用したリポジトリなし'}"
