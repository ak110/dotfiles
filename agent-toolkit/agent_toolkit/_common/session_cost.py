from __future__ import annotations

import collections
import dataclasses
import datetime
import math
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Literal, TypedDict

from agent_toolkit._common import model_pricing
from agent_toolkit._common.agy_records import usage_tokens


def _number(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _timestamp(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result if result.tzinfo is not None else result.replace(tzinfo=datetime.UTC)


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


def _snapshot(entries: list[dict[str, Any]]) -> _Snapshot | None:
    latest = None
    for line, entry in enumerate(entries):
        value = entry.get("totalCostUSD")
        if (
            entry.get("type") == "cost-state"
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        ):
            latest = _Snapshot(line, float(value), _timestamp(entry.get("timestamp")))
    return latest


def _claude_usages(
    entries: list[dict[str, Any]], *, include_missing: bool = False
) -> list[tuple[int, dict[str, Any], str | None, dict[str, Any]]]:
    latest: dict[str, tuple[int, dict[str, Any], str | None, dict[str, Any]]] = {}
    for line, entry in enumerate(entries):
        if entry.get("type") != "assistant":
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
    return [
        sample
        for sample in latest.values()
        if sample[2] != "<synthetic>" or any(sample[3].get(key, 0) != 0 for key in model_pricing.TOKEN_COMPONENTS)
    ]


class _NormalizedUsage(TypedDict):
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
    previous_total = None
    for line, entry in enumerate(entries):
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        if entry.get("type") == "turn_context":
            value = payload.get("model")
            model = value if isinstance(value, str) else None
        if entry.get("type") != "event_msg" or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        if not isinstance(info, dict):
            continue
        usage = info.get("last_token_usage")
        if not isinstance(usage, dict) and not recover_cumulative:
            continue
        total = info.get("total_token_usage")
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
                original = entry.get("_agy_original", entry)
                body = original.get("step_update", original)
                model = body.get("model")
                samples.append((line, entry, model if isinstance(model, str) else None, usage))
            continue
        body = entry.get("part")
        if not isinstance(body, dict):
            continue
        if engine == "opencode" and entry.get("type") == "step_finish" and isinstance(body.get("tokens"), dict):
            usage = body["tokens"]
            cache = usage.get("cache")
            cache = cache if isinstance(cache, dict) else {}
            normalized: _NormalizedUsage = {
                "input_tokens": _number(usage.get("input")),
                "output_tokens": _number(usage.get("output")),
                "cache_creation_input_tokens": _number(cache.get("write")),
                "cache_read_input_tokens": _number(cache.get("read")),
            }
            samples.append((line, entry, None, normalized))
    return samples


def _price_usage(model: str | None, usage: Mapping[str, Any]) -> tuple[dict[str, int], float | None]:
    tokens = {key: _number(usage.get(key)) for key in model_pricing.TOKEN_COMPONENTS}
    creation = usage.get("cache_creation")
    short_write = _number(creation.get("ephemeral_5m_input_tokens")) if isinstance(creation, dict) else 0
    return tokens, model_pricing.response_price(model, tokens, short_write_tokens=short_write)


_ChargeIdentity = tuple[object, ...]


@dataclasses.dataclass
class ChargeLedger:
    charges: dict[_ChargeIdentity, tuple[datetime.datetime | None, float]] = dataclasses.field(default_factory=dict)
    covered: set[_ChargeIdentity] = dataclasses.field(default_factory=set)
    snapshot: tuple[datetime.datetime | None, float] | None = None
    unseparated: bool = False
    covered_until: datetime.datetime | None = None
    """`snapshot`の累計が、同じ会話のサブエージェントの応答をどこまで含むか。  pyfltr: allow-comment"""


def _covered_until(entries: list[dict[str, Any]], snapshot: _Snapshot) -> datetime.datetime | None:
    """累計が確実に含む時刻を返す。時刻のない累計では、その前の行の最後の時刻を使う。  pyfltr: allow-comment

    累計の後の応答を含むと見なすと使用額を少なく見積もるため、時刻が確かな範囲だけを含むとする。
    2026-12-21、この端末でサブエージェントを使った59会話では、この時刻より後の子の応答は0件だった。
    """
    if snapshot.timestamp is not None:
        return snapshot.timestamp
    return max(
        (stamp for entry in entries[: snapshot.line] if (stamp := _timestamp(entry.get("timestamp"))) is not None),
        default=None,
    )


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
    # 同じ時刻・単価・量の別の利用を残し、非課金行の位置には依存しない。  pyfltr: allow-comment
    return (*key, occurrences[key])


def _identified_samples(
    engine: str, samples: Sequence[_UsageSample]
) -> Iterator[tuple[int, datetime.datetime | None, str | None, Mapping[str, Any] | None, _ChargeIdentity]]:
    occurrences: collections.Counter[_ChargeIdentity] = collections.Counter()
    for line, entry, model, usage in samples:
        moment = _timestamp(entry.get("timestamp"))
        yield line, moment, model, usage, _weekly_charge_identity(engine, entry, moment, model, usage, occurrences)


def weekly_record_ledger(
    record: CostRecord, start: datetime.datetime, end: datetime.datetime, *, itemize_untimed: bool = False
) -> ChargeLedger:
    """期間内の明細を返す。

    `itemize_untimed`は、時刻のない`cost-state`の累計を使わず、時刻とメッセージIDを持つ応答の明細だけで金額を出す。
    累計と明細の両方は数えない。累計には期間外の応答も含まれうるため、turnの期間の精算はこちらを使う。
    pyfltr: allow-comment
    """
    ledger = ChargeLedger()
    snapshot = _snapshot(record.entries) if record.engine == "claude" else None
    if itemize_untimed and snapshot is not None and snapshot.timestamp is None:
        snapshot = None
    if snapshot is not None and snapshot.amount:
        if snapshot.timestamp is None:
            ledger.unseparated = True
        elif snapshot.timestamp >= start:
            prefix = record.entries[: snapshot.line + 1]
            first = min(
                (stamp for entry in prefix if (stamp := _timestamp(entry.get("timestamp"))) is not None),
                default=snapshot.timestamp,
            )
            if first < start or (first < end <= snapshot.timestamp):
                ledger.unseparated = True
            elif snapshot.timestamp < end:
                ledger.snapshot = (snapshot.timestamp, snapshot.amount)
                ledger.covered_until = snapshot.timestamp

    samples = (
        _other_usages(record.entries, "agy")
        if record.engine == "gemini"
        else _claude_usages(record.entries)
        if record.engine == "claude"
        else _codex_usages(record.entries, recover_cumulative=True)
    )
    for line, moment, model, usage, key in _identified_samples(record.engine, samples):
        if snapshot is not None and line <= snapshot.line:
            if snapshot.timestamp is not None and (
                (snapshot.timestamp < start and moment is not None and moment >= start)
                or (snapshot.timestamp >= start and moment is None)
            ):
                ledger.unseparated = True
            if ledger.snapshot is not None:
                ledger.covered.add(key)
            continue
        if moment is None:
            ledger.unseparated = True
        elif start <= moment < end:
            if usage is None or (amount := _price_usage(model, usage)[1]) is None:
                ledger.unseparated = True
            else:
                ledger.charges[key] = (moment, amount)
    return ledger


def weekly_record_cost_usd(record: CostRecord, start: datetime.datetime, end: datetime.datetime) -> float | None:
    ledger = weekly_record_ledger(record, start, end)
    if ledger.unseparated:
        return None
    return math.fsum(
        [ledger.snapshot[1] if ledger.snapshot is not None else 0, *(amount for _, amount in ledger.charges.values())]
    )


def legacy_record_ledger(record: CostRecord) -> ChargeLedger:
    ledger = ChargeLedger()
    estimate_record(record, ledger=ledger)
    return ledger


def estimate_record(
    record: CostRecord, *, covered_by: _Snapshot | None = None, ledger: ChargeLedger | None = None
) -> CostEstimate:
    """Claude累積額を優先し、その後の応答か未収録部分だけを単価で補う。"""
    result = CostEstimate()
    snapshot = _snapshot(record.entries) if record.engine == "claude" and covered_by is None else None
    if snapshot is not None:
        result.reported_usd = snapshot.amount
        if ledger is not None and snapshot.amount:
            ledger.snapshot = (snapshot.timestamp, snapshot.amount)
            ledger.covered_until = _covered_until(record.entries, snapshot)
    samples = (
        _claude_usages(record.entries)
        if record.engine == "claude"
        else _codex_usages(record.entries)
        if record.engine == "codex"
        else _other_usages(record.entries, record.engine)
    )
    canonical = (
        {
            line: key
            for line, _, _, _, key in _identified_samples("codex", _codex_usages(record.entries, recover_cumulative=True))
        }
        if ledger is not None and record.engine == "codex"
        else {}
    )
    identified = (
        _identified_samples(record.engine, samples)
        if ledger is not None
        else (
            (line, _timestamp(entry.get("timestamp")) if covered_by is not None else None, model, usage, ())
            for line, entry, model, usage in samples
        )
    )
    for line, moment, model, usage, key in identified:
        if snapshot is not None and line <= snapshot.line:
            if ledger is not None and ledger.snapshot is not None:
                ledger.covered.add(key)
            continue
        if covered_by is not None:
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
            if ledger is not None:
                ledger.charges[canonical.get(line, key)] = (moment, amount)
    return result


def estimate_family(records: list[CostRecord], *, incomplete: bool = False) -> FamilyCost:
    """先頭をルートとして、各物理記録を1回だけ数え、親のClaude算出額との重複を除く。"""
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
    """消費量を読んだ行の、`entries`の中の位置。  pyfltr: allow-comment"""


def response_prices(engine: str, entries: list[dict[str, Any]]) -> Iterator[ResponsePrice]:
    """累積の請求額ではなく、応答ごとのAPI換算額と重複照合用の鍵を返す。  pyfltr: allow-comment"""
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
        yield ResponsePrice(moment, identity, model, tokens, short, price if raw else None, index)
