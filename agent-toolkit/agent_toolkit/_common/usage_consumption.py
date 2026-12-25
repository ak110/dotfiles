from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

_WOBBLE_PERCENT = 1.0
"""観測した読み取りの揺れの最大の幅（2026-12-22から24）。 pyfltr: allow-comment(判断の理由)"""
_RECOVERY_PERCENT = 3.0
"""回復とみなす低下の下限。

揺れを回復と取り違えると、使用率の全部を消費に含める。小さい回復を見落とす誤りは、回復の前の使用率までに収まる。
そのため、観測した揺れ（最大1.0）から離し、直前の値の半分未満へ下がることも条件にする。観測した回復は99から0だった。
pyfltr: allow-comment(判断の理由)
"""
_SAME_WINDOW_SECONDS = 3600.0


class Observation(NamedTuple):
    observed_at: float
    name: str | None
    resets_at: float | None
    used_percent: float
    last_observed_at: float | None = None


class Increase(NamedTuple):
    observed_at: float
    window: int
    percent: float
    restarted: bool
    recovered_at: float | None


@dataclass
class _Window:
    number: int
    resets_at: float | None
    peak: float
    last: dict[str | None, Observation] = field(default_factory=dict)
    current: set[str | None] = field(default_factory=set)


def _window_of(windows: list[_Window], row: Observation) -> _Window:
    for window in reversed(windows):
        if row.resets_at is None or window.resets_at is None or abs(row.resets_at - window.resets_at) <= _SAME_WINDOW_SECONDS:
            if row.resets_at is not None:
                window.resets_at = row.resets_at
            return window
    # 列の最初の値は、観測を始める前に使った分なので数えない。 pyfltr: allow-comment(判断の理由)
    window = _Window(len(windows), row.resets_at, 0.0 if windows else row.used_percent)
    windows.append(window)
    return window


def _recovered(before: float, used: float) -> bool:
    return before - used > _RECOVERY_PERCENT and used < before / 2


def increases(observations: Iterable[Observation]) -> Iterator[Increase]:
    """古い順の観測から、その観測までに増えた使用率を返す。

    それまでの最大値を超えた分だけを数え、読み取りの揺れや別の識別子の値で、同じ消費を2回足さない。
    リセット時刻が変わった後と、変わらないまま使用率が大きく下がった回復の後は、0からの消費として数える。
    回復の前の値のまま届く識別子は、その値も下がるまで返さない。 pyfltr: allow-comment(判断の理由)
    """
    windows: list[_Window] = []
    for row in observations:
        window = _window_of(windows, row)
        name, used = row.name, row.used_percent
        # 揺れが続いた低下を回復と取り違えないよう、最大値ではなく直前の値と比べる。 pyfltr: allow-comment(判断の理由)
        before = window.last.get(name, row)
        recovered = _recovered(before.used_percent, used)
        restarted = recovered or name not in window.current
        recovered_at = None
        if recovered and name in window.current:
            # 観測の途切れの間に使った分を短い時間で使ったと見積もると、使いすぎと誤って作業を止める。
            # pyfltr: allow-comment(判断の理由)
            recovered_at = row.observed_at if used == 0 else before.last_observed_at or before.observed_at
            window.current.clear()
            window.peak = 0.0
            window.resets_at = row.resets_at
        # 小さい低下は回復とみなさないため、今の最大値に近い値も回復後とみなす。 pyfltr: allow-comment(判断の理由)
        stale = restarted and not recovered and name in window.last and used > window.peak + _WOBBLE_PERCENT
        window.last[name] = row
        if stale:
            continue
        window.current.add(name)
        yield Increase(row.observed_at, window.number, max(0.0, used - window.peak), restarted, recovered_at)
        window.peak = max(window.peak, used)


def restarted_at(observations: Iterable[Observation]) -> float | None:
    return max((row.recovered_at for row in increases(observations) if row.recovered_at is not None), default=None)
