import datetime
from typing import Any

import pytest

from agent_toolkit._common import model_pricing, session_cost
from agent_toolkit._testing import session_tree


def _claude(identity: str, model: str, usage: dict[str, Any], *, timestamp: str = "2026-10-20T01:00:00Z") -> dict[str, Any]:
    return {"type": "assistant", "timestamp": timestamp, "message": {"id": identity, "model": model, "usage": usage}}


def _state(amount: float, start: str = "2026-10-20T00:00:00Z") -> dict[str, Any]:
    return session_tree.cost_state(amount, start)


_END = {"type": "system", "timestamp": "2026-10-20T02:00:00Z"}


def test_latest_claude_cost_state_covers_native_children_and_keeps_other_processes() -> None:
    root = session_cost.CostRecord(
        "root",
        "claude",
        [
            _claude("old", "unknown-model", {"input_tokens": 99, "output_tokens": 11}),
            _state(3),
            _state(7.25, "2026-10-20T02:00:00Z"),
            _claude(
                "new", "claude-opus-5-5", {"input_tokens": 1_000_000, "output_tokens": 0}, timestamp="2026-10-20T03:00:00Z"
            ),
        ],
    )
    native = session_cost.CostRecord(
        "native",
        "claude",
        [
            _claude("sub-old", "unknown-model", {"input_tokens": 1000, "output_tokens": 100}),
        ],
        "subagent",
        "root",
    )
    delegate = session_cost.CostRecord("delegate", "claude", [_END, _state(2.5)], parent_id="root")
    delegated_native = session_cost.CostRecord(
        "delegated-native",
        "claude",
        [
            _claude("other-old", "claude-opus-5-5", {"input_tokens": 10000, "output_tokens": 1000}),
        ],
        "subagent",
        "delegate",
    )
    result = session_cost.estimate_family([root, native, delegate, delegated_native, native])
    assert result["estimated_usd"] == pytest.approx(13.75)
    assert result["unknown_responses"] == 0
    assert result["breakdown"]["self"]["known_usd"] == pytest.approx(11.25)
    assert result["breakdown"]["claude_subagents"]["known_usd"] == 0
    assert result["breakdown"]["delegates"]["known_usd"] == pytest.approx(2.5)


def test_cost_state_only_parent_equals_reported_amount() -> None:
    root = session_cost.CostRecord("root", "claude", [_state(1), _END, _state(9.125)])
    child = session_cost.CostRecord(
        "sub",
        "claude",
        [
            _claude("message", "claude-opus-5-5", {"input_tokens": 1000, "output_tokens": 100}),
        ],
        "subagent",
        "root",
    )
    result = session_cost.estimate_family([root, child])
    assert result["estimated_usd"] == 9.125
    assert result["usage_estimate_usd"] == 0


def test_claude_resumption_prices_only_uncovered_responses() -> None:
    def response(hour: int) -> dict[str, Any]:
        return _claude(str(hour), "claude-opus-5-5", {"input_tokens": 1_000_000}, timestamp=f"2026-10-20T0{hour}:00:00Z")

    root = session_cost.CostRecord(
        "root", "claude", [response(0), response(1), _END, _state(3, "2026-10-20T01:00:00Z"), _state(5, "2026-10-20T02:00:00Z")]
    )
    child = session_cost.CostRecord("child", "claude", [response(i) for i in range(4)], "subagent", "root")
    cost = session_cost.estimate_family([root, child])
    assert cost["estimated_usd"] == 17
    assert cost["breakdown"]["self"]["usage_estimate_usd"] == 4
    assert cost["breakdown"]["claude_subagents"]["usage_estimate_usd"] == 8


def test_claude_latest_message_usage_and_cache_ttl() -> None:
    entries = [
        _claude("m", "claude-opus-5-5[1m]", {"input_tokens": 100, "output_tokens": 10}),
        _claude(
            "m",
            "claude-opus-5-5[1m]",
            {
                "input_tokens": 100,
                "output_tokens": 20,
                "cache_creation_input_tokens": 30,
                "cache_read_input_tokens": 50,
                "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20},
            },
        ),
    ]
    entries.append(
        {**_claude("request-copy", "claude-opus-5-5", {"input_tokens": 1000, "output_tokens": 10}), "type": "api-request-blob"}
    )
    result = session_cost.estimate_record(session_cost.CostRecord("root", "claude", entries)).to_json()
    assert result["estimated_usd"] == pytest.approx((100 * 4 + 20 * 20 + 10 * 5 + 20 * 8 + 50 * 0.2) / 1_000_000)


def test_codex_response_model_and_duplicate_token_notifications() -> None:
    sample = {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": 1000,
                    "cached_input_tokens": 600,
                    "cache_write_input_tokens": 30,
                    "output_tokens": 50,
                    "reasoning_output_tokens": 20,
                    "total_tokens": 1050,
                },
                "total_token_usage": {"total_tokens": 1050},
            },
        },
    }
    entries = [
        {"type": "turn_context", "payload": {"model": "gpt-6-sol"}},
        sample,
        sample,
        {"type": "turn_context", "payload": {"model": "gpt-6-luna"}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 10, "output_tokens": 20},
                    "total_token_usage": {"total_tokens": 30},
                },
            },
        },
    ]
    result = session_cost.estimate_record(session_cost.CostRecord("root", "codex", entries)).to_json()
    assert result["estimated_usd"] == pytest.approx(
        (400 * 2 + 600 * 0.2 + 30 * 2.5 + 50 * 10 + 10 * 0.1 + 20 * 0.5) / 1_000_000
    )


@pytest.mark.parametrize(
    ("model", "count", "expected"),
    [
        ("gpt-6.1-sol", 272_000, 0.544),
        ("gpt-6.1-sol", 272_001, 1.088004),
        ("claude-haiku-5-5", 100_000, 0.01),
        ("claude-haiku-5-5", 100_001, 0.0500005),
    ],
)
def test_price_brackets_follow_each_response_input(model: str, count: int, expected: float) -> None:
    assert model_pricing.response_price(model, {"input_tokens": count}) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("uncached", "expected"),
    [(200_000, (400_000 + 50_000 + 5200 + 1000) / 1e6), (200_001, (800_004 + 100_000 + 10_400 + 1500) / 1e6)],
)
def test_sol_62_prices_full_request_at_context_boundary(uncached: int, expected: float) -> None:
    tokens = {
        "input_tokens": uncached,
        "cache_creation_input_tokens": 20_000,
        "cache_read_input_tokens": 52_000,
        "output_tokens": 100,
    }
    assert model_pricing.response_price("gpt-6.2-sol", tokens) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("model", "count", "short_write", "expected"),
    [
        ("claude-fable-5-2", 1_000_000, 0, 8 + 16 + 0.20 + 40),
        ("claude-fable-5-2", 1_000_000, 1_000_000, 8 + 10 + 0.20 + 40),
        ("claude-mythos-5-2", 1_000_000, 0, 8 + 16 + 0.20 + 40),
        ("gpt-6.1-terra", 50_000, 0, (1 + 1.25 + 0.05 + 5) * 0.05),
        ("gpt-6.1-terra", 1_000_000, 0, 2 + 2.5 + 0.10 + 7.50),
        ("gpt-6.3-astra", 50_000, 0, (8 + 10 + 0.40 + 40) * 0.05),
        ("gpt-6.3-astra", 1_000_000, 0, 16 + 20 + 0.80 + 60),
        ("gpt-6.2-astra", 50_000, 0, (8 + 10 + 0.40 + 40) * 0.05),
        ("gpt-5.6-sol", 50_000, 0, (5 + 6.25 + 0.50 + 30) * 0.05),
        ("gpt-5.6-sol", 1_000_000, 0, 10 + 12.50 + 1 + 45),
    ],
)
def test_added_models_use_published_rates(model: str, count: int, short_write: int, expected: float) -> None:
    tokens: dict[str, int] = {name: count for name in model_pricing.TOKEN_COMPONENTS}
    assert model_pricing.response_price(model, tokens, short_write_tokens=short_write) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("engine", "entries", "input_tokens", "output_tokens"),
    [
        ("claude", [_claude("m", "future-model", {"input_tokens": 20, "output_tokens": 10})], 20, 10),
        (
            "agy",
            [
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "usage": {"input_tokens": 20, "output_tokens": 10}},
                }
            ],
            20,
            10,
        ),
        (
            "opencode",
            [{"type": "step_finish", "part": {"cost": 0, "tokens": {"input": 20, "output": 7, "reasoning": 3}}}],
            20,
            10,
        ),
    ],
)
def test_unknown_model_is_not_zero_cost(
    engine: str, entries: list[dict[str, Any]], input_tokens: int, output_tokens: int
) -> None:
    result = session_cost.estimate_family([session_cost.CostRecord("root", engine, entries)])
    assert result["estimated_usd"] is None
    assert result["unknown_responses"] == 1
    assert result["unknown_tokens"]["input_tokens"] == input_tokens
    assert result["unknown_tokens"]["output_tokens"] == output_tokens
    assert result["pricing"]["as_of"] == model_pricing.PRICE_DATE
    assert result["pricing"]["sources"]


def test_unknown_model_counts_include_children_once() -> None:
    root = session_cost.CostRecord("root", "claude", [_claude("1", "future-sol", {"input_tokens": 1})])
    child = session_cost.CostRecord(
        "child",
        "claude",
        [_claude("2", "future-sol", {"input_tokens": 2}), _claude("3", "other", {"output_tokens": 1})],
        "subagent",
        "root",
    )
    cost = session_cost.estimate_family([root, child, child])
    assert cost["unknown_responses"] == 3
    assert cost["unknown_models"] == {"future-sol": 2, "other": 1}
    assert cost["breakdown"]["self"]["unknown_models"] == {"future-sol": 1}
    assert cost["breakdown"]["claude_subagents"]["unknown_models"] == {"future-sol": 1, "other": 1}


def test_incomplete_family_keeps_known_subtotal() -> None:
    result = session_cost.estimate_family([session_cost.CostRecord("root", "claude", [_state(4.5)])], incomplete=True)
    assert result["estimated_usd"] is None
    assert result["known_usd"] == 4.5
    assert result["incomplete"]


def _weekly_cost(record: session_cost.CostRecord, start: datetime.datetime, end: datetime.datetime) -> float | None:
    prices = [
        price.usd
        for price in session_cost.response_prices(record.engine, record.entries)
        if price.moment is not None and start <= price.moment < end
    ]
    return None if None in prices else sum(price for price in prices if price is not None)


def test_weekly_codex_recovers_delta_before_discarding_outside_rows() -> None:
    start = datetime.datetime(2026, 11, 29, 15, tzinfo=datetime.UTC)
    before = start - datetime.timedelta(seconds=1)
    end = start + datetime.timedelta(days=7)

    def count(moment: datetime.datetime, total: int) -> dict[str, Any]:
        return {
            "type": "event_msg",
            "timestamp": moment.isoformat(),
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"total_tokens": total, "input_tokens": total, "output_tokens": 0}},
            },
        }

    record = session_cost.CostRecord(
        "codex",
        "codex",
        [
            {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}},
            count(before, 750_000),
            count(start, 1_000_000),
            count(start + datetime.timedelta(seconds=1), 1_000_000),
            count(end, 2_000_000),
        ],
    )
    assert _weekly_cost(record, start, end) == pytest.approx(
        model_pricing.response_price("gpt-5.6-sol", {"input_tokens": 250_000})
    )
    record.entries.pop(1)
    assert _weekly_cost(record, start, end) is None


def test_weekly_claude_keeps_the_boundary_and_counts_each_response_once() -> None:
    start = datetime.datetime(2026, 11, 29, 15, tzinfo=datetime.UTC)
    end = start + datetime.timedelta(days=7)
    entries = [
        _claude("previous", "claude-opus-5-5", {"input_tokens": 750_000}, timestamp="2026-11-29T14:59:59Z"),
        _claude("boundary", "claude-opus-5-5", {"input_tokens": 125_000}, timestamp=start.isoformat()),
        _claude("boundary", "claude-opus-5-5", {"input_tokens": 250_000}, timestamp=start.isoformat()),
        _claude("next", "claude-opus-5-5", {"input_tokens": 750_000}, timestamp=end.isoformat()),
    ]
    assert _weekly_cost(session_cost.CostRecord("claude", "claude", entries), start, end) == 1.0


def test_only_zero_usage_synthetic_responses_are_free() -> None:
    start = datetime.datetime(2026, 10, 20, tzinfo=datetime.UTC)
    end = start + datetime.timedelta(days=7)
    entries = [_claude("empty", "<synthetic>", {"input_tokens": 0, "output_tokens": 0})]
    record = session_cost.CostRecord("root", "claude", entries)
    assert session_cost.estimate_family([record])["estimated_usd"] == 0
    assert _weekly_cost(record, start, end) == 0
    assert session_cost.has_zero_cost_synthetic_responses("claude", entries)
    assert not session_cost.has_zero_cost_synthetic_responses("codex", entries)
    missing_usage = [{"type": "assistant", "timestamp": "2026-10-20T00:00:00Z", "message": {"id": "m", "model": "<synthetic>"}}]
    assert not session_cost.has_zero_cost_synthetic_responses("claude", missing_usage)
    assert [price.usd for price in session_cost.response_prices("claude", missing_usage)] == [None]
    entries.extend([_claude("paid", "<synthetic>", {"cache_read_input_tokens": 1}), _claude("other", "future", {})])
    assert session_cost.estimate_family([record])["unknown_models"] == {"<synthetic>": 1, "future": 1}


def test_neon_medium_standard_api_cost() -> None:
    usage = {"input_tokens": 100_000, "cache_read_tokens": 200_000, "output_tokens": 1000}
    entry = {"step_update": {"step_type": "agent_response", "model": "gemini-4-neon-medium", "usage": usage}}
    cost = session_cost.estimate_family([session_cost.CostRecord("root", "agy", [entry])])
    assert cost["estimated_usd"] == pytest.approx(0.345)
    assert "https://aistudio.google.com/docs/pricing#gemini-4-neon" in cost["pricing"]["sources"]


def test_hydrogen_medium_standard_api_cost() -> None:
    usage = {"input_tokens": 100_000, "cache_read_tokens": 200_000, "output_tokens": 1000}
    entry = {"step_update": {"step_type": "agent_response", "model": "gemini-4-hydrogen-medium", "usage": usage}}
    cost = session_cost.estimate_family([session_cost.CostRecord("root", "agy", [entry])])
    assert cost["unknown_models"] == {}
    assert cost["estimated_usd"] == pytest.approx(0.1725)
    assert "https://aistudio.google.com/docs/pricing#gemini-4-hydrogen" in cost["pricing"]["sources"]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-opus-5-5-medium", 0.46),
        ("claude-sonnet-5-5-medium", 0.23),
        ("claude-sonnet-5-5-low", 0.23),
        ("claude-opus-5-6-medium", 0.46),
        ("claude-opus-5-6-20261201-xhigh", 0.46),
        ("gemini-4-neon-high", 0.345),
        ("gemini-helium-medium", 0.1725),
        ("gemini-4-hydrogen-tiered", 0.1725),
        ("gemini-4-hydrogen-tiered-high", 0.1725),
        ("gemini-helium-tiered-xhigh", 0.1725),
    ],
)
def test_agy_effort_suffix_uses_standard_api_cost(model: str, expected: float) -> None:
    usage = {"input_tokens": 100_000, "cache_read_tokens": 200_000, "output_tokens": 1000}
    entry = {"step_update": {"step_type": "agent_response", "model": model, "usage": usage}}
    cost = session_cost.estimate_family([session_cost.CostRecord("root", "agy", [entry])])
    assert cost["unknown_models"] == {}
    assert cost["estimated_usd"] == pytest.approx(expected)


def test_supplemental_prices_apply_only_to_the_displayed_estimate() -> None:
    usage = {"input_tokens": 1_000_000}
    entry = {"step_update": {"step_type": "agent_response", "model": "gemini-9-neon-medium", "usage": usage}}
    entry["timestamp"] = "2026-12-13T01:00:00+00:00"
    record = session_cost.CostRecord("root", "gemini", [entry])
    prices = {
        "gemini-9-neon": model_pricing.ModelPrice((2, 0, 1, 4), "https://example.test/prices"),
        "gemini-4-neon": model_pricing.ModelPrice((99, 0, 99, 99), "https://example.test/prices"),
    }
    with model_pricing.supplemented(prices):
        shown = session_cost.estimate_family([record])
        assert model_pricing.response_price("gemini-4-neon", {"input_tokens": 1_000_000}) == 3
    assert shown["estimated_usd"] == pytest.approx(2) and "https://example.test/prices" in shown["pricing"]["sources"]
    assert session_cost.estimate_family([record])["unknown_models"] == {"gemini-9-neon-medium": 1}


@pytest.mark.parametrize(("model", "expected"), [("claude-sonnet-5-6", 0.23), ("claude-opus-5-6", 0.46)])
def test_claude_5_6_standard_api_cost(model: str, expected: float) -> None:
    usage = {"input_tokens": 100_000, "cache_read_input_tokens": 200_000, "output_tokens": 1000}
    entry = _claude("response", model, usage)
    cost = session_cost.estimate_family([session_cost.CostRecord("root", "claude", [entry])])
    assert cost["unknown_models"] == {}
    assert cost["estimated_usd"] == pytest.approx(expected)
