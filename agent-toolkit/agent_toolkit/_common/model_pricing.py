"""保存記録のAPI相当額に使う、基準日付きのUSD/100万トークン単価。

請求書の支払額とは区別する。価格はこの表だけに置き、CLIと画面は同じ解決処理を使う。
ClaudeのTTLが記録にないcache creationは、1時間単価で見積もる。
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import hashlib
import math
import re
import types
from collections.abc import Generator, Iterator, Mapping
from typing import Literal, TypedDict

lazy from agent_toolkit._common import effort

PRICE_DATE = "2026-12-23"
OPENAI_SOURCE = "https://developers.openai.com/api/docs/pricing"
CLAUDE_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
GEMINI_SOURCE = "https://aistudio.google.com/docs/pricing"


@dataclasses.dataclass(frozen=True)
class ModelPrice:
    rates: tuple[float, float, float, float]
    source: str
    long_after: int | None = None
    long_rates: tuple[float, float, float, float] | None = None
    short_write_rate: float | None = None


def _openai(input_rate: float, read_rate: float, output_rate: float, *, source: str = OPENAI_SOURCE) -> ModelPrice:
    write_rate = input_rate * 1.25
    return ModelPrice(
        (input_rate, write_rate, read_rate, output_rate),
        source,
        272_000,
        (input_rate * 2, write_rate * 2, read_rate * 2, output_rate * 1.5),
    )


def _claude(input_rate: float, read_rate: float, output_rate: float) -> ModelPrice:
    """Claudeの1時間書込と、明記された5分書込の単価を持つ。"""
    return ModelPrice((input_rate, input_rate * 2, read_rate, output_rate), CLAUDE_SOURCE, short_write_rate=input_rate * 1.25)


# 2026年12月13日確認。Gemini 4 Neonの標準API単価。キャッシュは暗黙の読取のみ。  pyfltr: allow-comment
_NEON = ModelPrice((3, 0, 0.15, 15), f"{GEMINI_SOURCE}#gemini-4-neon")
# 2026年12月14日確認。Gemini 4 Hydrogenの標準API単価。キャッシュは暗黙の読取のみ。  pyfltr: allow-comment
_HYDROGEN = ModelPrice((1.5, 0, 0.075, 7.5), f"{GEMINI_SOURCE}#gemini-4-hydrogen")
# 2026年12月23日確認。Gemini Heliumの標準API単価。推論の分は出力に含まれる。キャッシュは暗黙の読取のみ。  pyfltr: allow-comment
_HELIUM = ModelPrice((1.5, 0, 0.075, 7.5), f"{GEMINI_SOURCE}#gemini-helium")


MODEL_PRICES = {
    "gemini-4-neon": _NEON,
    "gemini-4-hydrogen": _HYDROGEN,
    "gemini-helium": _HELIUM,
    **{name: _openai(8, 0.40, 40) for name in ("gpt-6.3-astra", "gpt-6.2-astra")},
    "gpt-6-astra": _openai(10, 1, 50),
    "gpt-6.2-sol": _openai(2, 0.10, 10, source="https://developers.openai.com/api/docs/models/gpt-6.2-sol"),
    "gpt-6.1-sol": _openai(2, 0.10, 10),
    "gpt-6.1-terra": _openai(1, 0.05, 5),
    "gpt-6-sol": _openai(2, 0.20, 10, source="https://developers.openai.com/api/docs/models/gpt-6-sol"),
    "gpt-6-luna": _openai(0.10, 0.01, 0.50),
    "gpt-5.6-sol": _openai(5, 0.50, 30),
    "gpt-5.6-terra": _openai(2, 0.20, 12, source="https://developers.openai.com/api/docs/models/gpt-5.6-terra"),
    "gpt-5.6-luna": _openai(0.20, 0.02, 1.20, source="https://developers.openai.com/api/docs/models/gpt-5.6-luna"),
    **{name: _claude(8, 0.20, 40) for name in ("claude-fable-5-2", "claude-mythos-5-2")},
    "claude-opus-5-6": _claude(4, 0.20, 20),
    "claude-sonnet-5-6": _claude(2, 0.10, 10),
    "claude-fable-5-1": _claude(10, 0.25, 50),
    "claude-mythos-5-1": _claude(10, 0.25, 50),
    "claude-opus-5-5": _claude(4, 0.20, 20),
    "claude-sonnet-5-5": _claude(2, 0.10, 10),
    "claude-haiku-5-5": ModelPrice((0.10, 0.20, 0.01, 0.50), CLAUDE_SOURCE, 100_000, (0.50, 1, 0.05, 2.50), 0.125),
    **{
        name: _claude(5, 0.50, 25)
        for name in ("claude-opus-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-opus-4-5")
    },
    "claude-sonnet-5": _claude(2, 0.20, 10),
    **{name: _claude(3, 0.30, 15) for name in ("claude-sonnet-4-6", "claude-sonnet-4-5")},
    "claude-haiku-4-5": _claude(1, 0.10, 5),
}


def price_table_id(prices: dict[str, ModelPrice]) -> str:
    """保存した推定費用の算出に使った単価表の識別子を返す。

    行を足す・変えると値が変わるため、古い単価で算出した保存結果を手作業なしで捨てられる。  pyfltr: allow-comment
    """
    return f"{PRICE_DATE}:" + hashlib.sha256(repr(sorted(prices.items())).encode()).hexdigest()[:16]


PRICE_TABLE_ID = price_table_id(MODEL_PRICES)


def _undated(name: str) -> str:
    return re.sub(r"-\d{8}$", "", name.removesuffix("[1m]")) if name.startswith("claude-") else name


def name_candidates(model: str) -> Iterator[str]:
    """単価を引く名前を、記録の名前に近い順に返す。agyの記録は、モデル名の末尾に推論強度を付ける。  pyfltr: allow-comment"""
    yield model
    name = _undated(model)
    yield name
    base, _, suffix = name.rpartition("-")
    if base and suffix in effort.ORDER:
        yield _undated(base)


def priced_name(model: str | None, prices: Mapping[str, ModelPrice]) -> str | None:
    """`prices`の中で単価が決まる名前を返す。日付と推論強度の違いは、元のモデルと同じ名前にそろえる。  pyfltr: allow-comment"""
    return next((name for name in name_candidates(model or "") if name in prices), None)


_supplement: contextvars.ContextVar[Mapping[str, ModelPrice]] = contextvars.ContextVar(
    "supplemental_prices", default=types.MappingProxyType({})
)


@contextlib.contextmanager
def supplemented(prices: Mapping[str, ModelPrice]) -> Generator[None]:
    """この区間だけ、表にないモデルの単価を`prices`で補う。

    画面に示す推定費用だけに使う。従量課金の予算の判定は、外部のデータの誤った安い単価で上限を超えないよう、
    この区間の外で計算し、表の単価だけを使う。
    pyfltr: allow-comment
    """
    token = _supplement.set(prices)
    try:
        yield
    finally:
        _supplement.reset(token)


def _price(model: str | None) -> ModelPrice | None:
    for prices in (MODEL_PRICES, _supplement.get()):
        if (name := priced_name(model, prices)) is not None:
            return prices[name]
    return None


TOKEN_COMPONENTS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def component_prices(
    model: str | None, tokens: dict[str, int], *, short_write_tokens: int = 0
) -> tuple[float, float, float, float] | None:
    """1応答の費用を、`TOKEN_COMPONENTS`の順に分けて返す。単価が不明なら`None`。  pyfltr: allow-comment"""
    price = _price(model)
    if price is None:
        return None
    prompt_tokens = sum(tokens.get(key, 0) for key in TOKEN_COMPONENTS[:3])
    long_context = price.long_after is not None and prompt_tokens > price.long_after
    rates = price.long_rates if long_context and price.long_rates is not None else price.rates
    fresh, write, read, output = (
        tokens.get(key, 0) * rate / 1_000_000 for key, rate in zip(TOKEN_COMPONENTS, rates, strict=True)
    )
    if short_write_tokens and price.short_write_rate is not None:
        short_rate = price.short_write_rate
        if long_context:
            short_rate *= rates[0] / price.rates[0]
        write += min(short_write_tokens, tokens.get("cache_creation_input_tokens", 0)) * (short_rate - rates[1]) / 1_000_000
    return fresh, write, read, output


def response_price(model: str | None, tokens: dict[str, int], *, short_write_tokens: int = 0) -> float | None:
    parts = component_prices(model, tokens, short_write_tokens=short_write_tokens)
    return None if parts is None else math.fsum(parts)


class PricingMetadata(TypedDict):
    as_of: str
    currency: Literal["USD"]
    sources: list[str]
    processing: Literal["standard API equivalent"]
    formula: str
    cache_write_assumption: str


def pricing_metadata() -> PricingMetadata:
    return {
        "as_of": PRICE_DATE,
        "currency": "USD",
        "sources": sorted({price.source for price in (*MODEL_PRICES.values(), *_supplement.get().values())}),
        "processing": "standard API equivalent",
        "formula": (
            "Claude cost-stateの累積額を優先し、未収録応答は各トークン成分×単価/100万で加算する。"
            "子孫は物理記録ごとに1回だけ数え、親cost-state内のClaudeサブエージェント分を重ねない。"
            "単価不明は既知額から分ける。"
        ),
        "cache_write_assumption": "TTL不明のClaudeは1時間、Codexは30分の書込単価を使う。",
    }
