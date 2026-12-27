import datetime

import pytest

from agent_toolkit._common import review_quality

_SINCE = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
_UNTIL = _SINCE + datetime.timedelta(days=7)
_MIDDLE = _SINCE + datetime.timedelta(days=1)
_ALL_CHANNELS = dict.fromkeys(review_quality.CHANNELS, True)


def test_quality_summary_keeps_actual_zero_distinct_from_unknown() -> None:
    observation = review_quality.Observation(
        id="week",
        since=_SINCE,
        until=_UNTIL,
        channels=_ALL_CHANNELS,
        adopted={"wi": _MIDDLE},
        checkpoints={channel: ("record:42",) for channel in review_quality.CHANNELS},
    )
    batch = review_quality.QualityBatch(id="batch", observations=(observation,), decisions=())
    known = review_quality.summarize([batch], _SINCE, _UNTIL)
    assert known["adopted"] == 1
    assert known["incomplete_in_adopted"] == 0
    assert known["incomplete_rate"] == 0
    assert known["occurred"]["incomplete-wi"] == 0
    assert known["observed"] == dict.fromkeys(review_quality.AXES, 0)
    unknown = review_quality.summarize([], _SINCE, _UNTIL)
    assert unknown["adopted"] is None
    assert unknown["observed"] == dict.fromkeys(review_quality.AXES)
    no_denominator = review_quality.summarize(
        [batch.model_copy(update={"observations": (observation.model_copy(update={"adopted": None}),)})], _SINCE, _UNTIL
    )
    assert no_denominator["adopted"] is None
    assert no_denominator["observed"] == known["observed"]
    adoption_only = observation.model_copy(
        update={"channels": {channel: channel == "adoption" for channel in review_quality.CHANNELS}}
    )
    partial = review_quality.summarize([batch.model_copy(update={"observations": (adoption_only,)})], _SINCE, _UNTIL)
    assert partial["observed"]["incomplete-wi"] is None
    assert partial["occurred"]["incomplete-wi"] is None
    assert partial["incomplete_rate"] is None


def test_same_evidence_and_later_correction_are_not_new_counts() -> None:
    observed = _UNTIL + datetime.timedelta(days=1)
    first = review_quality.Decision(
        id="defect",
        at=observed,
        observed_at=observed,
        occurred_at=_MIDDLE,
        wi="wi",
        status="confirmed",
        axes=("user-defect", "incomplete-wi"),
        evidence=("chat",),
        references=("chat:8",),
    )
    correction = first.model_copy(
        update={"at": observed + datetime.timedelta(days=1), "evidence": ("chat", "comment"), "references": ("chat:8", "wi")}
    )
    other = first.model_copy(update={"id": "second-defect-in-same-wi", "evidence": ("other",)})
    new = review_quality.QualityBatch(id="new", observations=(), decisions=(correction, other))
    old = review_quality.QualityBatch(id="old", observations=(), decisions=(first,))
    by_change = review_quality.summarize([new, old, old], _SINCE, _UNTIL)
    assert by_change["occurred"] == {
        "incomplete-wi": 1,
        "premature-turn": None,
        "user-defect": 2,
        "unnecessary-confirmation": None,
        "self-detected": None,
        "self-fixed": None,
    }
    assert by_change["observed"]["user-defect"] is None
    by_report = review_quality.summarize([old, new, new], _UNTIL, _UNTIL + datetime.timedelta(days=7))
    assert by_report["observed"]["user-defect"] == 2
    assert by_report["observed"]["incomplete-wi"] == 1


def test_quality_change_rate_uses_only_confirmed_adoption_cohort() -> None:
    results = []
    for total, bad in ((100, 10), (300, 15)):
        adoption = {f"wi-{i}": _MIDDLE for i in range(total)}
        observation = review_quality.Observation(
            id="week",
            since=_SINCE,
            until=_UNTIL,
            channels=_ALL_CHANNELS,
            checkpoints={channel: ("record:42",) for channel in review_quality.CHANNELS},
            adopted=adoption,
        )
        decisions = [
            review_quality.Decision(
                id=wi,
                at=_MIDDLE,
                observed_at=_MIDDLE,
                occurred_at=_MIDDLE,
                wi=wi,
                status="confirmed",
                axes=("incomplete-wi",),
                evidence=(wi,),
                references=(wi,),
            )
            for wi in [*list(adoption)[:bad], "outside-adopted"]
        ]
        batch = review_quality.QualityBatch(id="batch", observations=(observation,), decisions=decisions)
        result = review_quality.summarize([batch], _SINCE, _UNTIL)
        assert result["adopted"] == total
        assert result["incomplete_in_adopted"] == bad
        assert result["observed"]["incomplete-wi"] == bad + 1
        results.append(result["incomplete_rate"])
    assert results == [0.1, 0.05]


def test_same_message_can_report_two_different_defects_but_not_duplicate_one() -> None:
    first = review_quality.Decision(
        id="search",
        at=_MIDDLE,
        observed_at=_MIDDLE,
        status="confirmed",
        axes=("user-defect",),
        evidence=("user",),
        references=("chat:8",),
        parts={"user": "text-range-1"},
    )
    second = first.model_copy(update={"id": "toolbar", "parts": {"user": "text-range-2"}})
    batch = review_quality.QualityBatch(id="window", observations=(), decisions=(first, second))
    assert review_quality.summarize([batch], _SINCE, _UNTIL)["observed"]["user-defect"] == 2
    duplicate = first.model_copy(update={"id": "duplicate"})
    with pytest.raises(ValueError, match="同じ根拠"):
        review_quality.summarize([batch.model_copy(update={"decisions": (first, duplicate)})], _SINCE, _UNTIL)


def test_known_adopted_wi_counts_in_adoption_rate_even_if_change_time_is_unknown() -> None:
    observation = review_quality.Observation(
        id="window",
        since=_SINCE,
        until=_UNTIL,
        channels=_ALL_CHANNELS,
        adopted={"wi": _MIDDLE},
        checkpoints={channel: ("source:8",) for channel in review_quality.CHANNELS},
    )
    decision = review_quality.Decision(
        id="defect",
        wi="wi",
        at=_MIDDLE,
        observed_at=_MIDDLE,
        status="confirmed",
        axes=("incomplete-wi",),
        evidence=("defect",),
        references=("wi:5",),
    )
    data = review_quality.QualityBatch(id="window", observations=(observation,), decisions=(decision,))
    summary = review_quality.summarize([data], _SINCE, _UNTIL)
    assert summary["unattributed"] == 1
    assert summary["incomplete_rate"] == 1


def test_wi_only_rate_uses_automatic_cohort_and_later_findings() -> None:
    observation = review_quality.Observation(
        id="week",
        since=_SINCE,
        until=_UNTIL,
        channels={channel: channel in {"awi-comment", "uwi-answer"} for channel in review_quality.CHANNELS},
        checkpoints={"awi-comment": ("notes",), "uwi-answer": ("notes",)},
    )
    decisions = tuple(
        review_quality.Decision(
            id=source,
            at=_UNTIL,
            observed_at=_UNTIL,
            wi="original.md",
            status="confirmed",
            axes=("incomplete-wi",),
            evidence=(source,),
            references=(source,),
        )
        for source in ("reply", "follow-up")
    )
    batch = review_quality.QualityBatch(id="batch", observations=(observation,), decisions=decisions)
    result = review_quality.summarize([batch], _SINCE, _UNTIL, cohort={"original.md", "other.md"})
    assert result["adopted"] == 2
    assert result["incomplete_in_adopted"] == 1
    assert result["incomplete_rate"] == 0.5
    assert not result["incomplete_rate_partial"]
    assert review_quality.summarize([batch], _SINCE, _UNTIL, cohort=set())["incomplete_rate"] is None
    assert review_quality.summarize([], _SINCE, _UNTIL, cohort={"other.md"})["incomplete_rate_partial"]


def test_late_unknown_or_missing_observation_limits_earlier_rate() -> None:
    later = _UNTIL + datetime.timedelta(days=1)
    week = review_quality.Observation(
        id="week",
        since=_SINCE,
        until=_UNTIL,
        channels=_ALL_CHANNELS,
        checkpoints={channel: ("notes",) for channel in review_quality.CHANNELS},
    )
    pending = review_quality.Decision(
        id="reply", at=_UNTIL, observed_at=_UNTIL, status="unknown", evidence=("reply",), references=("notes",)
    )
    first = review_quality.QualityBatch(id="first", observations=(week,), decisions=(pending,))
    assert review_quality.summarize([first], _SINCE, _UNTIL, cohort={"wi"})["incomplete_rate_partial"]
    resolved = pending.model_copy(update={"at": later, "status": "confirmed", "axes": ("incomplete-wi",), "wi": "wi"})
    second = review_quality.QualityBatch(id="second", observations=(), decisions=(resolved,))
    result = review_quality.summarize([first, second], _SINCE, _UNTIL, cohort={"wi"})
    assert not result["incomplete_rate_partial"]
    assert result["incomplete_rate"] == 1
    gap = week.model_copy(update={"id": "later", "since": _UNTIL, "until": later, "gaps": ("missing",)})
    missing = review_quality.QualityBatch(id="missing", observations=(gap,), decisions=())
    assert review_quality.summarize([first, second, missing], _SINCE, _UNTIL, cohort={"wi"})["incomplete_rate_partial"]


def test_unknown_without_wi_does_not_leak_into_earlier_periods() -> None:
    later = _UNTIL + datetime.timedelta(days=1)
    week = review_quality.Observation(
        id="week",
        since=_SINCE,
        until=_UNTIL,
        channels=_ALL_CHANNELS,
        checkpoints={channel: ("notes",) for channel in review_quality.CHANNELS},
    )
    later_unknown = review_quality.Decision(
        id="later-unknown", at=later, observed_at=later, status="unknown", evidence=("later",), references=("notes",)
    )
    targeted_unknown = review_quality.Decision(
        id="targeted-unknown",
        at=later,
        observed_at=later,
        wi="wi",
        status="unknown",
        evidence=("targeted",),
        references=("notes",),
    )
    batch = review_quality.QualityBatch(id="batch", observations=(week,), decisions=(later_unknown,))
    earlier = review_quality.summarize(
        [batch], _SINCE, _UNTIL, cohort={"wi"}, filtered_unknowns={"corrective-awi:source:surplus-improvement": 12}
    )
    assert earlier["incomplete_rate_unknown"] == 0
    assert earlier["incomplete_rate"] == 0.0
    assert earlier["incomplete_rate_partial"] is True
    assert "期間の後に判明した対象WIの無い未確定: 1件" in earlier["incomplete_rate_gaps"]
    assert any("対象外とした保存済み未確定: 12件" in gap for gap in earlier["incomplete_rate_gaps"])
    earlier_no_filtered = review_quality.summarize([batch], _SINCE, _UNTIL, cohort={"wi"})
    assert earlier_no_filtered["incomplete_rate_unknown"] == 0
    assert earlier_no_filtered["incomplete_rate_partial"] is True
    assert "期間の後に判明した対象WIの無い未確定: 1件" in earlier_no_filtered["incomplete_rate_gaps"]
    with_target = review_quality.QualityBatch(id="target", observations=(week,), decisions=(later_unknown, targeted_unknown))
    assert review_quality.summarize([with_target], _SINCE, _UNTIL, cohort={"wi"})["incomplete_rate_unknown"] == 1
