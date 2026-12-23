"""単価表にないモデルの推定費用を、公開の単価データで補う。

画面に示す推定費用だけに使い、従量課金の予算の判定には使わない（`model_pricing.supplemented`）。
単価のないモデルを見つけた時だけ、1日1回まで公開ファイルの全体を取得する。使ったモデル名は送らない。
pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import pathlib
import re
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from agent_toolkit._common import model_pricing
from agent_toolkit._common.atomic_file import atomic_write

logger = logging.getLogger(__name__)

SOURCE = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
FILENAME = "public-model-prices.json"
_INTERVAL_SEC = 24 * 60 * 60
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_VERSION = 1

_PROVIDERS = {"claude-": ("anthropic", ""), "gpt-": ("openai", ""), "gemini-": ("gemini", "gemini/")}
"""モデル名の先頭ごとの、公開データの提供元と、名前の前に付く文字列。  pyfltr: allow-comment"""

_RATE_KEY = re.compile(
    r"(input_cost_per_token|cache_creation_input_token_cost|cache_read_input_token_cost|output_cost_per_token)(_above_.+)?"
)
_CONDITION = re.compile(r"(?:_above_(?P<ttl>1hr|12hr))?(?:_above_(?P<long>\d+)k_tokens)?(?P<processing>_[a-z]+)?")


@dataclasses.dataclass(frozen=True)
class Prices:
    models: dict[str, model_pricing.ModelPrice] = dataclasses.field(default_factory=dict)
    attempted_at: float = 0.0

    @property
    def identity(self) -> str:
        """この単価で計算した結果を見分ける値。補う単価がなければ空にする。  pyfltr: allow-comment"""
        return hashlib.sha256(repr(sorted(self.models.items())).encode()).hexdigest()[:16] if self.models else ""


def _provider(name: str) -> tuple[str, str] | None:
    return next((value for prefix, value in _PROVIDERS.items() if name.startswith(prefix)), None)


def _rate(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        return None
    return round(value * 1_000_000, 9)


def parse_price(name: str, data: dict[str, Any]) -> model_pricing.ModelPrice | None:
    """標準の処理の単価を返す。形が分からず読めない単価があるモデルは`None`とする。  pyfltr: allow-comment"""
    provider = _provider(name)
    row = data.get(provider[1] + name) if provider else None
    if provider is None or not isinstance(row, dict) or row.get("litellm_provider") != provider[0] or "tiered_pricing" in row:
        return None
    rates: dict[tuple[str, str | None, int | None], float] = {}
    for key, value in row.items():
        matched = _RATE_KEY.fullmatch(key)
        if matched is None:
            continue
        condition = _CONDITION.fullmatch(matched[2] or "")
        if condition is None or (rate := _rate(value)) is None:
            return None
        if condition["processing"] is None:
            rates[matched[1], condition["ttl"], int(condition["long"]) * 1000 if condition["long"] else None] = rate
    thresholds = {long for _, _, long in rates if long is not None}
    if len(thresholds) > 1:
        return None
    reasoning = row.get("output_cost_per_reasoning_token")
    if reasoning is not None and _rate(reasoning) != rates.get(("output_cost_per_token", None, None)):
        return None

    claude = provider[0] == "anthropic"
    write_ttl = "1hr" if claude else None

    def components(long: int | None) -> tuple[float, float, float, float] | None:
        write = rates.get(("cache_creation_input_token_cost", write_ttl, long))
        if write is None and provider[0] == "gemini":
            write = 0.0
        read = rates.get(("cache_read_input_token_cost", None, long))
        fresh, output = (rates.get((key, None, long)) for key in ("input_cost_per_token", "output_cost_per_token"))
        if write is None or read is None or not fresh or not output:
            return None
        return fresh, write, read, output

    base = components(None)
    if base is None:
        return None
    long_after = next(iter(thresholds), None)
    long_rates = None if long_after is None else components(long_after)
    if long_after is not None and long_rates is None:
        return None
    short_write = rates.get(("cache_creation_input_token_cost", None, None)) if claude else None
    if claude and short_write is None:
        return None
    if short_write is not None and long_rates is not None:
        # 長い入力の5分書込は、入力の単価と同じ比で上がるものとして計算する。違う形なら読まない。  pyfltr: allow-comment
        long_short = rates.get(("cache_creation_input_token_cost", None, long_after))
        if long_short is None or not math.isclose(long_short, short_write * long_rates[0] / base[0]):
            return None
    return model_pricing.ModelPrice(base, SOURCE, long_after, long_rates, short_write)


def _fetch() -> dict[str, Any] | None:
    import requests  # noqa: PLC0415  # リモートのホストで動く一覧の取得もこのモジュールを読むが、そこには依存が入っていない

    try:
        with requests.get(SOURCE, timeout=(5, 30), stream=True) as response:
            if response.status_code != 200:
                return None
            body = bytearray()
            for chunk in response.iter_content(chunk_size=1 << 16):
                body.extend(chunk)
                if len(body) > _MAX_RESPONSE_BYTES:
                    return None
        data = json.loads(body)
    except OSError, ValueError, requests.RequestException:
        return None
    return data if isinstance(data, dict) else None


def load(path: pathlib.Path | None) -> Prices:
    """保存した単価を返す。読めない保存結果は、補う単価がないものとして扱う。  pyfltr: allow-comment"""
    if path is None:
        return Prices()
    try:
        return loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return Prices()


def dumps(prices: Prices) -> str:
    """保存と、リモートのホストへの受け渡しに使う文字列にする。  pyfltr: allow-comment"""
    models = {name: dataclasses.asdict(price) for name, price in sorted(prices.models.items())}
    return json.dumps({"version": _VERSION, "attempted_at": prices.attempted_at, "models": models})


def loads(text: str) -> Prices:
    try:
        payload = json.loads(text)
        if payload["version"] != _VERSION:
            return Prices()
        models = {
            name: model_pricing.ModelPrice(
                tuple(item["rates"]),
                item["source"],
                item["long_after"],
                None if item["long_rates"] is None else tuple(item["long_rates"]),
                item["short_write_rate"],
            )
            for name, item in payload["models"].items()
        }
        return Prices(models, float(payload["attempted_at"]))
    except ValueError, TypeError, KeyError, AttributeError:
        return Prices()


def missing_names(models: Iterable[str], prices: Prices) -> set[str]:
    """公開データで探す提供元のモデルのうち、表にも保存結果にも単価がない名前を返す。  pyfltr: allow-comment"""
    return {
        name
        for name in models
        if _provider(name)
        and model_pricing.priced_name(name, model_pricing.MODEL_PRICES) is None
        and model_pricing.priced_name(name, prices.models) is None
    }


class PublicPrices:
    """保存した単価を返し、足りない単価を画面を待たせずに取り直す。  pyfltr: allow-comment"""

    def __init__(self, path: pathlib.Path | None, *, fetch: Callable[[], dict[str, Any] | None] = _fetch) -> None:
        self._path = path
        self._fetch = fetch
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loaded: tuple[tuple[int, int], Prices] | None = None

    def current(self) -> Prices:
        if self._path is None:
            return Prices()
        try:
            status = self._path.stat()
        except OSError:
            return Prices()
        stamp = status.st_mtime_ns, status.st_size
        loaded = self._loaded
        if loaded is None or loaded[0] != stamp:
            loaded = self._loaded = stamp, load(self._path)
        return loaded[1]

    def request(self, models: Iterable[str]) -> threading.Thread | None:
        """単価のないモデルを見つけた時に呼ぶ。前の取得から1日たっていれば、背景で取得を始める。  pyfltr: allow-comment"""
        if self._path is None:
            return None
        from agent_toolkit._atk import usage_refresh  # noqa: PLC0415  # 依存の入っていないリモートのホストでは、ここへ来ない

        if usage_refresh.refresh_disabled():
            return None
        prices = self.current()
        missing = missing_names(models, prices)
        if not missing or 0 <= time.time() - prices.attempted_at < _INTERVAL_SEC:
            return None
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return None
            self._thread = threading.Thread(target=self._refresh, args=(missing,), name="atk-public-prices", daemon=True)
            self._thread.start()
            return self._thread

    def _refresh(self, missing: set[str]) -> None:
        assert self._path is not None
        previous = load(self._path)
        now = time.time()
        if 0 <= now - previous.attempted_at < _INTERVAL_SEC:
            return
        # 取得の途中で終わっても1日1回を守るため、取得の前に時刻を保存する。  pyfltr: allow-comment
        if not self._save(Prices(previous.models, now)):
            return
        data = self._fetch()
        if data is None:
            logger.info("公開の単価データを取得できないため、単価のないモデルは単価不明のまま示します")
            return
        models = dict(previous.models)
        for name in missing | previous.models.keys():
            for candidate in model_pricing.name_candidates(name):
                if (price := parse_price(candidate, data)) is not None:
                    models[candidate] = price
                    break
        self._save(Prices(models, now))

    def _save(self, prices: Prices) -> bool:
        assert self._path is not None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self._path, dumps(prices))
        except OSError as error:
            logger.warning(
                "公開の単価を保存できません: %s: %s。保存先の書込権限と空き容量を確認してください", self._path, error
            )
            return False
        return True
