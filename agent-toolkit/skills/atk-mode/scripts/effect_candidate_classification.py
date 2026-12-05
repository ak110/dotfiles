from __future__ import annotations

import dataclasses
import datetime
from collections.abc import Callable, Iterable, Mapping
from typing import Literal

State = Literal["観測可能", "適用機会待ち", "配布未確認", "記録不明"]
_ORDER = {"観測可能": 0, "適用機会待ち": 1, "配布未確認": 2, "記録不明": 3}


@dataclasses.dataclass(frozen=True)
class Release:
    version: str
    commit: str
    date: datetime.datetime


@dataclasses.dataclass(frozen=True)
class Change:
    package: str
    commits: frozenset[str]
    paths: frozenset[str]


@dataclasses.dataclass(frozen=True)
class Observation:
    time: datetime.datetime
    version: str
    package: str
    location: str
    path: str | None = None


@dataclasses.dataclass(frozen=True)
class Result:
    name: str
    state: State
    reason: str
    releases: tuple[Release, ...] = ()
    running: tuple[Observation, ...] = ()
    candidates: tuple[Observation, ...] = ()

    def order(self) -> tuple[int, str, str]:
        published = max((release.date.isoformat() for release in self.releases), default="")
        return _ORDER[self.state], published if self.state == "観測可能" else "", self.name


def _first_on_linear_history(recorded: tuple[Release, ...], contains: Callable[[Release], bool]) -> int:
    """first-parent上の公開タグの列で、対応commitを含む最初の位置を二分探索で求める。

    first-parent上の各公開タグは先行する公開タグのコミットを含むため、含むかどうかは列の途中で一度だけ切り替わる。
    任意のタグの列ではこの前提が成り立たないため、タグには使わない。pyfltr: allow-comment
    """
    low, high = 0, len(recorded)
    while low < high:
        middle = (low + high) // 2
        if contains(recorded[middle]):
            high = middle
        else:
            low = middle + 1
    return low


def classify(
    name: str,
    adopted: datetime.datetime | None,
    changes: Iterable[Change],
    releases: Mapping[str, tuple[Release, ...]],
    observations: Mapping[str, tuple[Observation, ...]],
    *,
    retains_period: bool,
    includes: Callable[[str, str], bool],
    first_parent_packages: frozenset[str] = frozenset(),
    development: Mapping[str, str] | None = None,
    incomplete: bool = False,
) -> Result:
    """`development`は開発バージョンの文字列から、そのバージョンの生成元のコミットへの対応である。

    開発バージョンは公開タグの列に無いため、対応commitを祖先に持つかで稼働を判定する。
    `incomplete`は読めなかった記録があることを表し、記録に基づく否定の結果を記録不明に変える。pyfltr: allow-comment
    """
    built = development or {}

    def unconfirmed(state: State, reason: str, *evidence: tuple) -> Result:
        if incomplete:
            return Result(name, "記録不明", f"記録の欠測で否定できない: {reason}", *evidence)
        return Result(name, state, reason, *evidence)

    if adopted is None:
        return Result(name, "記録不明", "処理日時不明")
    affected = tuple(changes)
    if not affected:
        return Result(name, "記録不明", "対応commit不明")
    if any(not change.package for change in affected):
        return Result(name, "記録不明", "実行時のバージョンを判定できない変更")
    published: list[Release] = []
    running: list[Observation] = []
    candidates: list[Observation] = []
    for change in affected:
        recorded = releases.get(change.package, ())

        def contains(release: Release, commits: frozenset[str] = change.commits) -> bool:
            return all(includes(commit, release.commit) for commit in commits)

        if change.package in first_parent_packages:
            qualifying = recorded[_first_on_linear_history(recorded, contains) :]
        else:
            qualifying = tuple(release for release in recorded if contains(release))
        if not qualifying:
            return Result(name, "配布未確認", f"未公開: {change.package}", tuple(published))
        published.append(qualifying[0])
        versions = {release.version for release in qualifying}
        seen = tuple(row for row in observations.get(change.package, ()) if row.time >= adopted)
        current = tuple(
            row
            for row in seen
            if row.version in versions
            or ((commit := built.get(row.version)) is not None and all(includes(c, commit) for c in change.commits))
        )
        if not current:
            if not retains_period:
                return unconfirmed("記録不明", "期間外の記録", tuple(published))
            if not seen:
                return unconfirmed("記録不明", f"実行時のバージョンが不明: {change.package}", tuple(published))
            return unconfirmed(
                "配布未確認",
                f"対応commitを含む公開バージョンまたは開発commitでの稼働を確認できない: {change.package}",
                tuple(published),
                seen[:1],
            )
        running.append(min(current, key=lambda row: row.time))
        matches = (row for row in current if row.path in change.paths)
        if (candidate := min(matches, key=lambda row: row.time, default=None)) is not None:
            candidates.append(candidate)
    if candidates and len(candidates) == len(published):
        return Result(name, "観測可能", "稼働中の適用候補あり", tuple(published), tuple(running), tuple(candidates))
    if not retains_period:
        return unconfirmed("記録不明", "期間外の記録", tuple(published), tuple(running))
    return unconfirmed("適用機会待ち", "稼働中の適用候補なし", tuple(published), tuple(running))
