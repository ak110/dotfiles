from __future__ import annotations

import datetime
from collections import Counter
from collections.abc import Mapping
from typing import Literal, Self, TypedDict

import pydantic

from agent_toolkit._common.display_time import format_display_time_with_offset

Axis = Literal["incomplete-wi", "premature-turn", "user-defect", "unnecessary-confirmation", "self-detected", "self-fixed"]
Channel = Literal["conversation", "awi-comment", "uwi-answer", "adoption"]
AXES: tuple[Axis, ...] = (
    "incomplete-wi",
    "premature-turn",
    "user-defect",
    "unnecessary-confirmation",
    "self-detected",
    "self-fixed",
)
CHANNELS: tuple[Channel, ...] = ("conversation", "awi-comment", "uwi-answer", "adoption")


class Summary(TypedDict):
    since: str
    until: str
    coverage: dict[Channel, bool]
    gaps: list[str]
    adopted: int | None
    incomplete_in_adopted: int | None
    incomplete_rate: float | None
    incomplete_rate_partial: bool
    incomplete_rate_unknown: int
    incomplete_rate_gaps: list[str]
    checkpoints: dict[Channel, list[str]]
    observed: dict[str, int | None]
    occurred: dict[str, int | None]
    unattributed: int
    unknown: int


class _Record(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", frozen=True)
    id: str = pydantic.Field(min_length=1)


class Decision(_Record):
    at: pydantic.AwareDatetime
    observed_at: pydantic.AwareDatetime
    occurred_at: pydantic.AwareDatetime | None = None
    wi: str | None = None
    status: Literal["confirmed", "excluded", "unknown"]
    axes: tuple[Axis, ...] = ()
    evidence: tuple[str, ...] = pydantic.Field(min_length=1)
    references: tuple[str, ...] = pydantic.Field(min_length=1)
    parts: dict[str, str] = pydantic.Field(default_factory=dict)

    @pydantic.model_validator(mode="after")
    def _coherent(self) -> Self:
        if self.observed_at > self.at or (self.occurred_at is not None and self.occurred_at > self.observed_at):
            raise ValueError("品質判定の時刻が発生・判明・判定の順になっていない")
        if bool(self.axes) != (self.status == "confirmed") or len(set(self.axes)) != len(self.axes):
            raise ValueError("確定した品質事象だけが重複のない評価区分を持つ")
        if any(key not in self.evidence or not part for key, part in self.parts.items()):
            raise ValueError("別の指摘を分ける位置は当該根拠の空でない識別子にする")
        if "incomplete-wi" in self.axes and not self.wi:
            raise ValueError("完了不備の判定には当該WIが必要")
        return self


class Observation(_Record):
    since: pydantic.AwareDatetime
    until: pydantic.AwareDatetime
    channels: dict[Channel, bool]
    adopted: dict[str, pydantic.AwareDatetime] | None = None
    checkpoints: dict[Channel, tuple[str, ...]]
    gaps: tuple[str, ...] = ()

    @pydantic.model_validator(mode="after")
    def _coherent(self) -> Self:
        if self.since >= self.until or set(self.channels) != set(CHANNELS):
            raise ValueError("観測には時刻区間と全経路の観測可否が必要")
        if any(self.channels[channel] and not self.checkpoints.get(channel) for channel in CHANNELS):
            raise ValueError("観測済みの経路には観測した対象と到達位置が必要")
        if self.adopted is not None and not self.channels["adoption"]:
            raise ValueError("採用の観測が未確認の区間に分母は置けない")
        if self.adopted is not None and any(not self.since <= at < self.until for at in self.adopted.values()):
            raise ValueError("採用時刻が観測区間の外にある")
        return self


class QualityBatch(_Record):
    version: Literal[1] = 1
    notes_revision: str | None = pydantic.Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    observations: tuple[Observation, ...]
    decisions: tuple[Decision, ...]


def _covered(
    spans: list[tuple[datetime.datetime, datetime.datetime]], since: datetime.datetime, until: datetime.datetime
) -> bool:
    through = since
    for start, end in sorted(spans):
        if start > through:
            break
        through = max(end, through)
        if through >= until:
            return True
    return False


def current_decisions(batches: list[QualityBatch]) -> dict[str, Decision]:
    decisions: dict[str, Decision] = {}
    for batch in batches:
        for row in batch.decisions:
            prior = decisions.get(row.id)
            if prior is not None and prior.at == row.at and prior != row:
                raise ValueError(f"同時点の判定が競合している: {row.id}")
            if prior is None or prior.at < row.at:
                decisions[row.id] = row
    owners: dict[tuple[Axis, str, str], list[str]] = {}
    for decision in decisions.values():
        for axis in decision.axes:
            for evidence in dict.fromkeys(decision.evidence):
                owners.setdefault((axis, evidence, decision.parts.get(evidence, "")), []).append(decision.id)
    if shared := [
        f"{evidence}{f'（{part}）' if part else ''} [{axis}]: {', '.join(ids)}"
        for (axis, evidence, part), ids in owners.items()
        if len(ids) > 1
    ]:
        raise ValueError(
            f"同じ根拠を同じ区分の複数事象に割り当てている: {' / '.join(shared)}。"
            "別々の指摘なら、各判定のpartsに根拠の中の位置を書いて分け、同じ事象なら1つの判定にまとめる"
        )
    return decisions


def summarize(
    batches: list[QualityBatch],
    since: datetime.datetime,
    until: datetime.datetime,
    *,
    cohort: set[str] | None = None,
    filtered_unknowns: Mapping[str, int] | None = None,
) -> Summary:
    if since.tzinfo is None or until.tzinfo is None or since >= until:
        raise ValueError("タイムゾーン付きの開始時刻と、それより後の終了時刻を指定する")
    decisions = current_decisions(batches)
    observations: dict[str, Observation] = {}
    for batch in batches:
        for observation in batch.observations:
            if observation.id in observations and observations[observation.id] != observation:
                raise ValueError(f"同じ観測IDの内容が異なる: {observation.id}")
            observations[observation.id] = observation
    in_range = [row for row in observations.values() if row.since < until and since < row.until]
    with_adoptions = [row for row in in_range if row.adopted is not None and all(row.channels.values()) and not row.gaps]
    adopted = cohort
    if adopted is None and _covered([(row.since, row.until) for row in with_adoptions], since, until):
        adopted = {wi for row in with_adoptions for wi, at in (row.adopted or {}).items() if since <= at < until}
    matched: set[str] = set()
    channels = {
        channel: _covered([(row.since, row.until) for row in in_range if row.channels[channel]], since, until)
        for channel in CHANNELS
    }
    if cohort is not None:
        channels["adoption"] = True
    axis_channel: dict[Axis, Channel] = {
        "incomplete-wi": "adoption",
        "premature-turn": "conversation",
        "user-defect": "conversation",
        "unnecessary-confirmation": "conversation",
        "self-detected": "conversation",
        "self-fixed": "conversation",
    }

    def counts_or_unknown(counts: Counter[str]) -> dict[str, int | None]:
        return {
            axis: counts[axis]
            if counts[axis]
            or (
                channels[axis_channel[axis]]
                and (
                    axis not in ("incomplete-wi", "user-defect", "unnecessary-confirmation")
                    or (channels["conversation"] and channels["awi-comment"] and channels["uwi-answer"])
                )
                and not any(row.gaps for row in in_range)
            )
            else None
            for axis in AXES
        }

    observed: Counter[str] = Counter()
    occurred: Counter[str] = Counter()
    incomplete_observed: set[str] = set()
    incomplete_occurred: set[str] = set()
    uncertain = 0
    unresolved_in_cohort = 0
    later_unattributed_unknown = 0
    unattributed = 0
    for row in decisions.values():
        by_observed_at = since <= row.observed_at < until
        by_occurred_at = row.occurred_at is not None and since <= row.occurred_at < until
        if row.status == "unknown":
            if by_observed_at:
                uncertain += 1
            if adopted is not None:
                if row.wi in adopted or (row.wi is None and since <= row.observed_at <= until):
                    unresolved_in_cohort += 1
                elif row.wi is None and row.observed_at > until:
                    later_unattributed_unknown += 1
        if row.status != "confirmed":
            continue
        if adopted is not None and row.wi in adopted and "incomplete-wi" in row.axes:
            matched.add(row.wi)
        if by_observed_at and row.occurred_at is None:
            unattributed += 1
        for applies, counts, incomplete in (
            (by_observed_at, observed, incomplete_observed),
            (by_occurred_at, occurred, incomplete_occurred),
        ):
            if not applies:
                continue
            counts.update(axis for axis in row.axes if axis != "incomplete-wi")
            if "incomplete-wi" in row.axes and row.wi is not None:
                incomplete.add(row.wi)
    observed["incomplete-wi"] = len(incomplete_observed)
    occurred["incomplete-wi"] = len(incomplete_occurred)
    follow_up = [row for row in observations.values() if row.until > since]
    rate_gaps = {gap for row in follow_up for gap in row.gaps}
    if later_unattributed_unknown > 0:
        rate_gaps.add(f"期間の後に判明した対象WIの無い未確定: {later_unattributed_unknown}件")
    if filtered_unknowns:
        total_filtered = sum(filtered_unknowns.values())
        if total_filtered > 0:
            detail = "・".join(f"{key} {count}件" for key, count in sorted(filtered_unknowns.items()) if count > 0)
            rate_gaps.add(f"対象外とした保存済み未確定: {total_filtered}件（{detail}）")
    through = max([until, *(row.until for row in follow_up)])
    for channel in ("awi-comment", "uwi-answer"):
        if not _covered([(row.since, row.until) for row in follow_up if row.channels[channel]], since, through):
            span = f"{format_display_time_with_offset(since)}〜{format_display_time_with_offset(through)}"
            rate_gaps.add(f"{channel}: {span}に未観測の区間あり")
    return {
        "since": since.astimezone().isoformat(),
        "until": until.astimezone().isoformat(),
        "coverage": channels,
        "gaps": sorted({gap for row in in_range for gap in row.gaps}),
        "adopted": len(adopted) if adopted is not None else None,
        "incomplete_in_adopted": len(matched) if adopted is not None else None,
        "incomplete_rate": len(matched) / len(adopted)
        if adopted and (cohort is not None or not unresolved_in_cohort)
        else None,
        "incomplete_rate_partial": bool(unresolved_in_cohort or rate_gaps),
        "incomplete_rate_unknown": unresolved_in_cohort,
        "incomplete_rate_gaps": sorted(rate_gaps),
        "checkpoints": {
            channel: sorted({item for row in in_range for item in row.checkpoints.get(channel, ())}) for channel in CHANNELS
        },
        "observed": counts_or_unknown(observed),
        "occurred": counts_or_unknown(occurred),
        "unattributed": unattributed,
        "unknown": uncertain,
    }
