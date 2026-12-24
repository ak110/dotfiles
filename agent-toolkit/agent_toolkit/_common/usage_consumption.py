"""使用率の観測の列から、使った分を求める。  pyfltr: allow-comment"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

_WOBBLE_PERCENT = 1.0
"""読み取りの揺れとみなす低下の上限。

2026-12-22から24の観測では、揺れの低下は最大で1.0、回復の低下は99.0だった。
pyfltr: allow-comment
"""
_SAME_WINDOW_SECONDS = 3600.0


class Observation(NamedTuple):
    observed_at: float
    name: str | None
    """同じ枠を別々に読んだ値を分ける識別子。  pyfltr: allow-comment"""
    resets_at: float | None
    used_percent: float


class Increase(NamedTuple):
    observed_at: float
    window: int
    """リセット時刻で分けた期間の番号。期間の途中の回復では変わらない。  pyfltr: allow-comment"""
    percent: float
    restarted: bool
    """期間の最初か回復の直後に、その識別子で初めて読んだ値か。ほかの識別子とのずれを含みうる。  pyfltr: allow-comment"""


@dataclass
class _Window:
    number: int
    resets_at: float | None
    peak: float
    last: dict[str | None, float] = field(default_factory=dict)
    # 最後の回復より後の値を読めた識別子。  pyfltr: allow-comment
    current: set[str | None] = field(default_factory=set)


def _window_of(windows: list[_Window], row: Observation) -> _Window:
    for window in reversed(windows):
        if row.resets_at is None or window.resets_at is None or abs(row.resets_at - window.resets_at) <= _SAME_WINDOW_SECONDS:
            if row.resets_at is not None:
                window.resets_at = row.resets_at
            return window
    # 列の最初の値は、観測を始める前に使った分なので数えない。  pyfltr: allow-comment
    window = _Window(len(windows), row.resets_at, 0.0 if windows else row.used_percent)
    windows.append(window)
    return window


def increases(observations: Iterable[Observation]) -> Iterator[Increase]:
    """古い順の観測から、その観測までに増えた使用率を返す。  pyfltr: allow-comment

    それまでの最大値を超えた分だけを数え、読み取りの揺れや別の識別子の値で、同じ消費を2回足さない。
    リセット時刻が変わった後と、変わらないまま使用率が下がった回復の後は、0からの消費として数える。
    回復の前の値のまま届く識別子は、その値も下がるまで返さない。
    """
    windows: list[_Window] = []
    for row in observations:
        window = _window_of(windows, row)
        name, used = row.name, row.used_percent
        # 揺れが続いた低下を回復と取り違えないよう、最大値ではなく直前の値と比べる。  pyfltr: allow-comment
        recovered = window.last.get(name, used) - used > _WOBBLE_PERCENT
        restarted = recovered or name not in window.current
        if recovered and name in window.current:
            window.current.clear()
            window.peak = 0.0
            # 時刻のない値で始まった期間に、後から届く時刻を結び付ける。  pyfltr: allow-comment
            window.resets_at = row.resets_at
        # 使用率が小さい時の回復は揺れと見分けられないため、今の最大値に近い値も回復後とみなす。  pyfltr: allow-comment
        stale = restarted and not recovered and name in window.last and used > window.peak + _WOBBLE_PERCENT
        window.last[name] = used
        if stale:
            continue
        window.current.add(name)
        yield Increase(row.observed_at, window.number, max(0.0, used - window.peak), restarted)
        window.peak = max(window.peak, used)
