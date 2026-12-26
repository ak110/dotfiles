from __future__ import annotations

import dataclasses
import datetime
import math
import pathlib
import threading
import time
from collections.abc import Callable
from time import monotonic
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import (
    derived_index,
    model_pricing,
    payg_ledgers,
    payg_spending,
    session_record_paths,
)

JST = datetime.timezone(datetime.timedelta(hours=9))
UNLIMITED = "unlimited"
WALLET_PROTOCOL = 2
ACCOUNT_NAME_MAX_LENGTH = 64
SPEND_CACHE_SECONDS = 60.0
ENGINES = ("claude", "codex", "gemini")
_spend_cache: dict[tuple[str, float], _SpendSample] = {}
_spend_cache_lock = threading.Lock()


class _StaleHost(TypedDict):
    host: str
    fetched_at: float


class _BudgetSetting(TypedDict):
    host: str
    setting: str


class BudgetSnapshot(TypedDict):
    key_configured: NotRequired[bool]
    usage_state: NotRequired[Literal["positive", "zero", "unknown"]]
    engine: str
    reason: NotRequired[str]
    setting: str
    budget_usd: float | None
    unlimited: bool
    used_usd: float
    remaining_usd: float | None
    week_start: str
    allowed: bool
    account: str
    own_used_usd: float
    shared_hosts: list[str]
    stale_hosts: list[_StaleHost]
    missing_hosts: list[str]
    budget_settings: list[_BudgetSetting]


class DisplayFields(TypedDict, total=False):
    key_configured: bool
    usage_state: Literal["positive", "zero", "unknown"]
    reason: str


@dataclasses.dataclass(frozen=True)
class PeerUsage:
    host: str
    used_usd: float
    budget_usd: float | None
    unlimited: bool
    fetched_at: float
    reserved_usd: float = 0.0
    stale: bool = False
    wallet_protocol: bool = False

    @property
    def setting(self) -> str:
        return UNLIMITED if self.unlimited or self.budget_usd is None else normalize_budget(str(self.budget_usd))


@dataclasses.dataclass(frozen=True)
class PaygBudgetStatus:
    engine: str
    raw: str
    budget_usd: float | None
    unlimited: bool
    used_usd: float
    week_start: datetime.datetime
    allowed: bool
    account: str = ""
    own_used_usd: float | None = None
    shared_hosts: tuple[str, ...] = ()
    stale_hosts: tuple[tuple[str, float], ...] = ()
    missing_hosts: tuple[str, ...] = ()
    budget_settings: tuple[tuple[str, str], ...] = ()
    reserved_usd: float = 0.0
    peer_reserved_usd: float = 0.0
    margin_usd: float = 0.0
    shared_unresolved: bool = False
    wallet_protocol: bool = False
    reason: str = ""
    usage_measured: bool = False

    @property
    def requires_shared_authority(self) -> bool:
        return bool(self.shared_hosts or self.missing_hosts or self.shared_unresolved)

    @property
    def remaining_usd(self) -> float | None:
        if self.unlimited or self.budget_usd is None:
            return None
        return max(0.0, self.budget_usd - self.used_usd)

    def to_json(self) -> BudgetSnapshot:
        return {
            "engine": self.engine,
            **({"reason": self.reason} if self.reason else {}),
            "setting": self.raw,
            "budget_usd": self.budget_usd,
            "unlimited": self.unlimited,
            "used_usd": round(self.used_usd, 4),
            "remaining_usd": None if self.remaining_usd is None else round(self.remaining_usd, 4),
            "week_start": self.week_start.isoformat(),
            "allowed": self.allowed,
            "account": self.account,
            "own_used_usd": round(self.used_usd if self.own_used_usd is None else self.own_used_usd, 4),
            "shared_hosts": list(self.shared_hosts),
            "stale_hosts": [{"host": host, "fetched_at": fetched_at} for host, fetched_at in self.stale_hosts],
            "missing_hosts": list(self.missing_hosts),
            "budget_settings": [{"host": host, "setting": setting} for host, setting in self.budget_settings],
        }


def parse_budget(raw: str) -> float | None:
    text = raw.strip()
    if text == UNLIMITED:
        return None
    try:
        value = float(text)
    except ValueError as error:
        raise ValueError(Check.MISTAKE.explain("0以上の数値（USD）、またはunlimitedで指定する")) from error
    if not math.isfinite(value) or value < 0:
        raise ValueError(Check.MISTAKE.explain("0以上の数値（USD）、またはunlimitedで指定する"))
    return value


def normalize_budget(raw: str) -> str:
    text = raw.strip()
    if text == UNLIMITED:
        return UNLIMITED
    value = parse_budget(text)
    assert value is not None
    if value == 0:
        return "0"
    if value.is_integer():
        return str(int(value))
    return f"{value:g}"


def week_start_jst(now: datetime.datetime | None = None) -> datetime.datetime:
    current = datetime.datetime.now(tz=JST) if now is None else now.astimezone(JST)
    sunday = current - datetime.timedelta(days=current.isoweekday() % 7)
    return sunday.replace(hour=0, minute=0, second=0, microsecond=0)


def budget_setting_key(engine: str) -> str:
    if engine not in ENGINES:
        raise KeyError(engine)
    return f"{engine}_payg_weekly_budget_usd"


def account_setting_key(engine: str) -> str:
    if engine not in ENGINES:
        raise KeyError(engine)
    return f"{engine}_payg_account"


def parse_account(raw: str) -> str:
    name = raw.strip()
    if len(name) > ACCOUNT_NAME_MAX_LENGTH or any(not char.isprintable() for char in name):
        raise ValueError(
            Check.MISTAKE.explain(f"{ACCOUNT_NAME_MAX_LENGTH}文字以内の表示できる文字で指定する（空文字列でこの端末だけの枠）")
        )
    return name


@dataclasses.dataclass
class _Measurement:
    complete: bool = False


def weekly_payg_spend_usd(
    engine: str, *, now: datetime.datetime | None = None, measurement: _Measurement | None = None
) -> float:
    spending = payg_spending.default()
    complete = spending.refresh(engine, now=now)
    if measurement is not None:
        measurement.complete = complete
    return spending.balance(engine, now=now).used_usd


class _SpendSample(NamedTuple):
    measured_at: float
    used: float
    usd_per_second: float
    complete: bool = False

    def estimate(self, current: float) -> tuple[float, float]:
        return self.used, self.usd_per_second * max(0.0, current - self.measured_at)


def _spend_sample(used: float, current: float, week_elapsed: float, previous: _SpendSample | None) -> _SpendSample:
    if previous is not None and current > previous.measured_at:
        speed = max(0.0, used - previous.used) / (current - previous.measured_at)
    else:
        speed = used / max(1.0, week_elapsed)
    return _SpendSample(current, used, speed)


def _cached_weekly_spend(engine: str, start: datetime.datetime, measurement: _Measurement | None = None) -> tuple[float, float]:
    key = (engine, start.timestamp())
    current = monotonic()
    with _spend_cache_lock:
        cached = _spend_cache.get(key)
        if cached is not None and current - cached.measured_at < SPEND_CACHE_SECONDS:
            if measurement is not None:
                measurement.complete = cached.complete
            return cached.estimate(current)
    evidence = measurement or _Measurement()
    used = weekly_payg_spend_usd(engine, measurement=evidence)
    sample = _spend_sample(used, current, time.time() - start.timestamp(), cached)._replace(complete=evidence.complete)
    with _spend_cache_lock:
        for stale in [cached_key for cached_key in _spend_cache if cached_key[0] == engine]:
            del _spend_cache[stale]
        _spend_cache[key] = sample
    return sample.estimate(monotonic())


def _limit(budget_usd: float | None, unlimited: bool) -> float:
    return math.inf if unlimited or budget_usd is None else budget_usd


def with_peers(status: PaygBudgetStatus, peers: list[PeerUsage], missing: tuple[str, ...]) -> PaygBudgetStatus:
    """今回取得できなかった端末は最後に取得できた値（`stale`）で合算し、取得できない間に禁止が許可へ変わらないよ
    うにする。 pyfltr: allow-comment(判断の理由)
    """
    if not peers:
        return dataclasses.replace(status, missing_hosts=missing)
    used = math.fsum([status.used_usd, *(peer.used_usd for peer in peers)])
    limits = [_limit(status.budget_usd, status.unlimited), *(_limit(peer.budget_usd, peer.unlimited) for peer in peers)]
    limit = min(limits)
    unlimited = math.isinf(limit)
    budget = None if unlimited else limit
    settings = (("", status.raw), *((peer.host, peer.setting) for peer in peers)) if len(set(limits)) > 1 else ()
    return dataclasses.replace(
        status,
        budget_usd=budget,
        unlimited=unlimited,
        used_usd=used,
        peer_reserved_usd=math.fsum(peer.reserved_usd for peer in peers),
        own_used_usd=status.used_usd,
        shared_hosts=tuple(peer.host for peer in peers),
        stale_hosts=tuple((peer.host, peer.fetched_at) for peer in peers if peer.stale),
        missing_hosts=missing,
        budget_settings=settings,
        allowed=not status.reason and (unlimited or (budget is not None and budget > 0.0 and used < budget)),
    )


UNREADABLE_GEMINI_RESPONSE = "agyの記録に、使用量か単価を読めない応答があります。"
NO_GEMINI_RECORD = "agyの記録から単価のあるモデルの使用量を確認できません。"


_unchanged_files: dict[pathlib.Path, tuple[list[int], Any]] = {}


def _read_unless_unchanged[T](path: pathlib.Path, read: Callable[[], tuple[T, bool]]) -> T:
    """開けなかった結果を残すと、ファイルが変わらない限り誤った使用額が続くため、次の照会で読み直す。
    `atk serve`の設定画面は30秒ごとに使用額と`gemini_models`を照会するため、変わらない全件の読み直しが常時の
    負荷になる。 pyfltr: allow-comment(判断の理由)
    """
    try:
        stamp = derived_index.identity(path.stat())
    except OSError:
        return read()[0]
    kept = _unchanged_files.get(path)
    if kept is not None and kept[0] == stamp:
        return kept[1]
    value, opened = read()
    if opened:
        _unchanged_files[path] = (stamp, value)
    return value


def _gemini_record_models(path: pathlib.Path) -> tuple[set[str] | None, bool]:
    entries, complete = payg_ledgers.read_record(path)
    return payg_ledgers.gemini_usage_models(entries if complete else []), complete or bool(entries)


def gemini_models() -> tuple[frozenset[str], str]:
    if not any(name.startswith("gemini-") for name in model_pricing.MODEL_PRICES):
        return frozenset(), "Geminiのモデル単価がないため従量課金を使えません。"
    measured: set[str] = set()
    recorded: set[str] = set()
    unreadable = False
    try:
        for session_id, path in session_record_paths.payg_record_paths("gemini"):
            models = _read_unless_unchanged(path, lambda path=path: _gemini_record_models(path))
            if models is None:
                unreadable = True
            elif models:
                measured.update(models)
                recorded.add(session_id)
        if payg_spending.default().ended_sessions("gemini") - recorded:
            return frozenset(), "agyの従量課金の使用量またはモデル単価を確認できません。"
    except OSError, ValueError:
        return frozenset(), "agyの使用量を取得できません。"
    if measured:
        return frozenset(measured), ""
    if unreadable:
        return frozenset(), UNREADABLE_GEMINI_RESPONSE
    return frozenset(), NO_GEMINI_RECORD


def is_record_notice(status: PaygBudgetStatus) -> bool:
    return status.engine == "gemini" and status.reason in (NO_GEMINI_RECORD, UNREADABLE_GEMINI_RESPONSE)


def display_fields(status: PaygBudgetStatus, *, key_configured: bool) -> DisplayFields:
    gemini = status.engine == "gemini"
    known = status.usage_measured and not status.reason and (not gemini or key_configured)
    fields: DisplayFields = {}
    if gemini and not key_configured:
        fields["key_configured"] = False
    if round(status.used_usd, 4) == 0:
        fields["usage_state"] = "positive" if status.used_usd > 0 else "zero" if known else "unknown"
    if status.reason and not is_record_notice(status):
        fields["reason"] = status.reason
    return fields


def check_payg_budget(
    engine: str,
    raw_budget: str,
    *,
    now: datetime.datetime | None = None,
    include_usage_when_disabled: bool = False,
    account: str = "",
) -> PaygBudgetStatus:
    budget = parse_budget(raw_budget)
    start = week_start_jst(now)
    if budget == 0.0 and not include_usage_when_disabled:
        return PaygBudgetStatus(
            engine=engine,
            raw=normalize_budget(raw_budget),
            budget_usd=0.0,
            unlimited=False,
            used_usd=0.0,
            week_start=start,
            allowed=False,
            account=account,
        )
    measurement = _Measurement()
    used, margin = (
        _cached_weekly_spend(engine, start, measurement)
        if now is None
        else (weekly_payg_spend_usd(engine, now=now, measurement=measurement), 0.0)
    )
    reason = gemini_models()[1] if engine == "gemini" else ""
    unlimited = budget is None
    allowed = unlimited or (budget is not None and budget > 0.0 and used < budget)
    return PaygBudgetStatus(
        engine=engine,
        raw=normalize_budget(raw_budget),
        budget_usd=budget,
        unlimited=unlimited,
        used_usd=used,
        week_start=start,
        allowed=allowed and not reason,
        reason=reason,
        account=account,
        margin_usd=margin,
        usage_measured=measurement.complete,
    )
