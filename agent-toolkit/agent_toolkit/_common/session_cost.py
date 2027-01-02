from __future__ import annotations

import collections
import dataclasses
import datetime
import math
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Literal, TypedDict

from agent_toolkit._common import display_time, model_pricing
from agent_toolkit._common.agy_records import recorded_at, response_model, usage_tokens
from agent_toolkit._common.record_operations import opencode_usage, token_count
from agent_toolkit._common.record_rows import is_codex_event, original_id


def _number(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


@dataclasses.dataclass(frozen=True)
class CostRecord:
    record_id: str
    engine: str
    entries: list[dict[str, Any]]
    role: Literal["main", "subagent", "session"] = "session"
    parent_id: str | None = None


class CostAmounts(TypedDict):
    estimated_usd: float | None
    known_usd: float
    reported_usd: float
    usage_estimate_usd: float
    unknown_responses: int
    unknown_models: dict[str, int]
    unknown_tokens: dict[str, int]
    incomplete: bool


class _Breakdown(TypedDict):
    self: CostAmounts
    claude_subagents: CostAmounts
    delegates: CostAmounts


class FamilyCost(CostAmounts):
    breakdown: _Breakdown
    pricing: model_pricing.PricingMetadata


@dataclasses.dataclass
class CostEstimate:
    reported_usd: float = 0
    usage_estimate_usd: float = 0
    unknown_models: collections.Counter[str] = dataclasses.field(default_factory=collections.Counter)
    unknown_tokens: dict[str, int] = dataclasses.field(default_factory=lambda: dict.fromkeys(model_pricing.TOKEN_COMPONENTS, 0))
    incomplete: bool = False

    def add(self, other: CostEstimate) -> None:
        self.reported_usd = math.fsum((self.reported_usd, other.reported_usd))
        self.usage_estimate_usd = math.fsum((self.usage_estimate_usd, other.usage_estimate_usd))
        self.unknown_models.update(other.unknown_models)
        self.incomplete |= other.incomplete
        for key, value in other.unknown_tokens.items():
            self.unknown_tokens[key] += value

    def to_json(self) -> CostAmounts:
        known = math.fsum((self.reported_usd, self.usage_estimate_usd))
        return {
            "estimated_usd": known if not self.unknown_models and not self.incomplete else None,
            "known_usd": known,
            "reported_usd": self.reported_usd,
            "usage_estimate_usd": self.usage_estimate_usd,
            "unknown_responses": self.unknown_models.total(),
            "unknown_models": dict(self.unknown_models),
            "unknown_tokens": dict(self.unknown_tokens),
            "incomplete": self.incomplete,
        }


@dataclasses.dataclass(frozen=True)
class _Snapshot:
    line: int
    amount: float
    timestamp: datetime.datetime | None
    start: datetime.datetime | None

    def before_start(self, moment: datetime.datetime | None) -> bool:
        return self.start is not None and moment is not None and moment < self.start


def _snapshot(entries: list[dict[str, Any]]) -> _Snapshot | None:
    latest = None
    start = None
    for line, entry in enumerate(entries):
        value = entry.get("totalCostUSD")
        if (
            entry.get("type") == "cost-state"
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        ):
            if latest is None:
                # 再開時にはそれまでの累積額を引き継ぐため、最初の累積額の開始時刻だけを使う。 pyfltr: allow-comment(外部制約)
                millis = entry.get("startTime")
                if type(millis) is int and 0 <= millis < 253_402_300_800_000:
                    start = datetime.datetime.fromtimestamp(millis / 1000, datetime.UTC)
            latest = (line, float(value))
    if latest is None:
        return None
    line, amount = latest
    timestamp = None
    for index in range(line, -1, -1):
        timestamp = display_time.parse_or_utc(entries[index].get("timestamp"))
        if timestamp is not None:
            break
    return _Snapshot(line, amount, timestamp, start)


def _is_zero_usage_synthetic(model: str | None, usage: Mapping[str, Any]) -> bool:
    return (
        model == "<synthetic>"
        and any(key in usage for key in model_pricing.TOKEN_COMPONENTS)
        and all(type(usage.get(key, 0)) is int and usage.get(key, 0) == 0 for key in model_pricing.TOKEN_COMPONENTS)
    )


def _claude_latest_usages(
    entries: list[dict[str, Any]], *, include_missing: bool = False
) -> dict[str, tuple[int, dict[str, Any], str | None, dict[str, Any]]]:
    latest: dict[str, tuple[int, dict[str, Any], str | None, dict[str, Any]]] = {}
    for line, entry in enumerate(entries):
        if entry.get("type") != "assistant" or original_id(entry) is not None:
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        identity = message.get("id")
        key = f"message:{identity}" if isinstance(identity, str) else f"line:{line}"
        model = message.get("model")
        usage = message.get("usage")
        if not isinstance(usage, dict) or (include_missing and not usage):
            if not include_missing or key in latest:
                continue
            usage = {}
        latest[key] = (line, entry, model if isinstance(model, str) else None, usage)
    return latest


def _claude_usages(
    entries: list[dict[str, Any]], *, include_missing: bool = False
) -> list[tuple[int, dict[str, Any], str | None, dict[str, Any]]]:
    return [
        sample
        for sample in _claude_latest_usages(entries, include_missing=include_missing).values()
        if not _is_zero_usage_synthetic(sample[2], sample[3])
    ]


def has_zero_cost_synthetic_responses(engine: str, entries: list[dict[str, Any]]) -> bool:
    return engine == "claude" and any(
        _is_zero_usage_synthetic(sample[2], sample[3]) for sample in _claude_latest_usages(entries).values()
    )


class _NormalizedUsage(TypedDict):
    codex_service_tier: str | None
    input_tokens: int
    cache_creation_input_tokens: int
    cache_read_input_tokens: int
    output_tokens: int


_UsageSample = tuple[int, dict[str, Any], str | None, Mapping[str, Any] | None]


def _cumulative_token_delta(total: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, int] | None:
    if previous is None or "input_tokens" not in total or "output_tokens" not in total:
        return None
    keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    if "input_tokens" not in previous or "output_tokens" not in previous:
        return None
    if any(type(sample[key]) is not int or sample[key] < 0 for sample in (previous, total) for key in keys if key in sample):
        return None
    delta = {key: _number(total.get(key)) - _number(previous.get(key)) for key in keys}
    return delta if min(delta.values()) >= 0 else None


def _codex_usages(entries: list[dict[str, Any]], *, recover_cumulative: bool = False) -> list[_UsageSample]:
    samples: list[_UsageSample] = []
    model = None
    tier = None
    previous_total = None
    for line, entry in enumerate(entries):
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        if entry.get("type") == "turn_context":
            tier = payload.get("service_tier", payload.get("serviceTier"))
            value = payload.get("model")
            model = value if isinstance(value, str) else None
        count = token_count(payload) if is_codex_event(entry) else None
        if count is None:
            continue
        usage = count.last
        if not isinstance(usage, dict) and not recover_cumulative:
            continue
        total = count.total
        if isinstance(total, dict) and "total_tokens" in total:
            if total == previous_total:
                continue
            if not isinstance(usage, dict):
                usage = _cumulative_token_delta(total, previous_total)
            previous_total = dict(total)
        if not isinstance(usage, dict):
            if isinstance(total, dict):
                samples.append((line, entry, model, None))
            continue
        if not any(_number(value) for value in usage.values()):
            continue
        normalized: _NormalizedUsage = {
            "codex_service_tier": tier if isinstance(tier, str) else None,
            "input_tokens": max(_number(usage.get("input_tokens")) - _number(usage.get("cached_input_tokens")), 0),
            "cache_creation_input_tokens": _number(usage.get("cache_write_input_tokens")),
            "cache_read_input_tokens": _number(usage.get("cached_input_tokens")),
            "output_tokens": _number(usage.get("output_tokens")),
        }
        samples.append((line, entry, model, normalized))
    return samples


def _other_usages(entries: list[dict[str, Any]], engine: str) -> list[_UsageSample]:
    samples: list[_UsageSample] = []
    for line, entry in enumerate(entries):
        if engine in ("agy", "gemini"):
            usage = usage_tokens(entry)
            if usage is not None:
                samples.append((line, entry, response_model(entry), usage))
            continue
        if engine != "opencode":
            continue
        if entry.get("_opencode_sqlite") and entry.get("type") == "assistant":
            message = entry.get("message")
            if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                model = message.get("model")
                samples.append((line, entry, model if isinstance(model, str) else None, message["usage"]))
        elif entry.get("type") == "step_finish":
            body = entry.get("part")
            if isinstance(body, dict) and isinstance(body.get("tokens"), dict):
                samples.append((line, entry, None, opencode_usage(body["tokens"])))
    return samples


def _price_usage(model: str | None, usage: Mapping[str, Any]) -> tuple[dict[str, int], float | None]:
    tokens = {key: _number(usage.get(key)) for key in model_pricing.TOKEN_COMPONENTS}
    creation = usage.get("cache_creation")
    short_write = _number(creation.get("ephemeral_5m_input_tokens")) if isinstance(creation, dict) else 0
    price = model_pricing.response_price(model, tokens, short_write_tokens=short_write)
    if price is not None and usage.get("codex_service_tier") == "priority":
        price *= model_pricing.CODEX_PRIORITY_MULTIPLIER
    return tokens, price


_ChargeIdentity = tuple[object, ...]


def _weekly_charge_identity(
    engine: str,
    entry: dict[str, Any],
    moment: datetime.datetime | None,
    model: str | None,
    usage: Mapping[str, Any] | None,
    occurrences: collections.Counter[_ChargeIdentity],
) -> _ChargeIdentity:
    message = entry.get("message")
    if engine == "claude" and isinstance(message, dict) and isinstance(identity := message.get("id"), str):
        return ("response", identity)
    parts = tuple(_number(usage.get(key)) for key in model_pricing.TOKEN_COMPONENTS) if usage is not None else None
    creation = usage.get("cache_creation") if usage is not None else None
    short_write = _number(creation.get("ephemeral_5m_input_tokens")) if isinstance(creation, dict) else 0
    key = ("usage", moment, model, parts, short_write)
    occurrences[key] += 1
    return (*key, occurrences[key])


def _moment(engine: str, entry: dict[str, Any]) -> datetime.datetime | None:
    return display_time.parse_or_utc(recorded_at(entry) if engine in ("agy", "gemini") else entry.get("timestamp"))


def _identified_samples(
    engine: str, samples: Sequence[_UsageSample]
) -> Iterator[tuple[int, datetime.datetime | None, str | None, Mapping[str, Any] | None, _ChargeIdentity]]:
    occurrences: collections.Counter[_ChargeIdentity] = collections.Counter()
    for line, entry, model, usage in samples:
        moment = _moment(engine, entry)
        yield line, moment, model, usage, _weekly_charge_identity(engine, entry, moment, model, usage, occurrences)


def estimate_record(record: CostRecord, *, covered_by: _Snapshot | None = None) -> CostEstimate:
    result = CostEstimate()
    snapshot = _snapshot(record.entries) if record.engine == "claude" and covered_by is None else None
    if snapshot is not None:
        result.reported_usd = snapshot.amount
    samples = (
        _claude_usages(record.entries)
        if record.engine == "claude"
        else _codex_usages(record.entries)
        if record.engine == "codex"
        else _other_usages(record.entries, record.engine)
    )
    for line, entry, model, usage in samples:
        if snapshot is not None and line <= snapshot.line and not snapshot.before_start(_moment(record.engine, entry)):
            continue
        if covered_by is not None:
            moment = _moment(record.engine, entry)
            if not covered_by.before_start(moment):
                if moment is None or covered_by.timestamp is None:
                    result.incomplete = True
                    continue
                if moment <= covered_by.timestamp:
                    continue
        if usage is None:
            continue
        tokens, amount = _price_usage(model, usage)
        if amount is None:
            result.unknown_models[model or ""] += 1
            for key, value in tokens.items():
                result.unknown_tokens[key] += value
        else:
            result.usage_estimate_usd += amount
    return result


def estimate_family(records: list[CostRecord], *, incomplete: bool = False) -> FamilyCost:
    if not records:
        raise ValueError("費用集計にはルート記録が必要である")
    by_id = {record.record_id: record for record in records}
    root = records[0]
    groups = {key: CostEstimate() for key in ("self", "claude_subagents", "delegates")}
    for record in by_id.values():
        owner = record
        seen = {owner.record_id}
        while owner.role == "subagent" and owner.parent_id in by_id and owner.parent_id not in seen:
            owner = by_id[owner.parent_id]
            seen.add(owner.record_id)
        covered = _snapshot(owner.entries) if owner is not record and owner.engine == "claude" else None
        group = (
            "self"
            if record.record_id == root.record_id
            else "claude_subagents"
            if owner.record_id == root.record_id and record.role == "subagent"
            else "delegates"
        )
        groups[group].add(estimate_record(record, covered_by=covered))
    total = CostEstimate(incomplete=incomplete)
    for amount in groups.values():
        total.add(amount)
    return {
        **total.to_json(),
        "breakdown": {
            "self": groups["self"].to_json(),
            "claude_subagents": groups["claude_subagents"].to_json(),
            "delegates": groups["delegates"].to_json(),
        },
        "pricing": model_pricing.pricing_metadata(),
    }


@dataclasses.dataclass(frozen=True, slots=True)
class ResponsePrice:
    moment: datetime.datetime | None
    identity: _ChargeIdentity
    model: str | None
    tokens: dict[str, int]
    short_write: int
    usd: float | None
    index: int
    tier_recorded: bool = False


def response_prices(engine: str, entries: list[dict[str, Any]]) -> Iterator[ResponsePrice]:
    samples = (
        _claude_usages(entries, include_missing=True)
        if engine == "claude"
        else _codex_usages(entries, recover_cumulative=True)
        if engine == "codex"
        else _other_usages(entries, engine)
    )
    for index, moment, model, raw, identity in _identified_samples(engine, samples):
        tokens, price = _price_usage(model, raw or {})
        creation = (raw or {}).get("cache_creation")
        short = _number(creation.get("ephemeral_5m_input_tokens")) if isinstance(creation, dict) else 0
        short = min(short, tokens["cache_creation_input_tokens"])
        yield ResponsePrice(
            moment,
            identity,
            model,
            tokens,
            short,
            price if raw else None,
            index,
            (raw or {}).get("codex_service_tier") is not None,
        )
