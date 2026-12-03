from __future__ import annotations

import dataclasses
import datetime
import json
import math
import pathlib
import threading
import time
from typing import Any

from agent_toolkit._common import session_cost, session_cost_records, session_record_paths, session_registry

JST = datetime.timezone(datetime.timedelta(hours=9))
UNLIMITED = "unlimited"
SPEND_CACHE_SECONDS = 60.0
ENGINES = ("claude", "codex")
_spend_cache: dict[tuple[str, str, float], tuple[float, float]] = {}
_spend_cache_lock = threading.Lock()


@dataclasses.dataclass(frozen=True)
class PaygBudgetStatus:
    engine: str
    raw: str
    budget_usd: float | None
    unlimited: bool
    used_usd: float
    week_start: datetime.datetime
    allowed: bool

    @property
    def remaining_usd(self) -> float | None:
        if self.unlimited or self.budget_usd is None:
            return None
        return max(0.0, self.budget_usd - self.used_usd)

    def to_json(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "setting": self.raw,
            "budget_usd": self.budget_usd,
            "unlimited": self.unlimited,
            "used_usd": round(self.used_usd, 4),
            "remaining_usd": None if self.remaining_usd is None else round(self.remaining_usd, 4),
            "week_start": self.week_start.isoformat(),
            "allowed": self.allowed,
        }


def parse_budget(raw: str) -> float | None:
    text = raw.strip()
    if text == UNLIMITED:
        return None
    try:
        value = float(text)
    except ValueError as error:
        raise ValueError("0以上の数値（USD）、またはunlimitedで指定する") from error
    if not math.isfinite(value) or value < 0:
        raise ValueError("0以上の数値（USD）、またはunlimitedで指定する")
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
    monday = current - datetime.timedelta(days=current.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def budget_setting_key(engine: str) -> str:
    if engine not in ENGINES:
        raise KeyError(engine)
    return f"{engine}_payg_weekly_budget_usd"


def _is_payg_record(info: session_registry.ResumeInfo, *, engine: str, codex_payg_provider: str) -> bool:
    if info.engine != engine:
        return False
    if engine == "claude":
        return info.claude_connection == "payg"
    return bool(codex_payg_provider) and info.codex_model_provider == codex_payg_provider


def _session_record_entries(path: pathlib.Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    entries.append(item)
    except OSError:
        return []
    return entries


def _payg_sessions(
    *,
    engine: str,
    codex_payg_provider: str,
    start_ts: float,
    state_root: pathlib.Path | None,
    recent_records: set[str],
) -> dict[str, bool]:
    directory = session_registry.registry_directory(state_root)
    sessions = {}
    for path in directory.glob("*.json"):
        try:
            previously_selected = path.stat().st_mtime >= start_ts
        except OSError:
            previously_selected = False
        session_id = path.stem
        if not previously_selected and session_id not in recent_records:
            continue
        try:
            resolution = session_registry.resolve(session_id, state_root=state_root)
        except OSError, ValueError:
            continue
        info = resolution.resume_info
        if info is not None and _is_payg_record(info, engine=engine, codex_payg_provider=codex_payg_provider):
            sessions[session_id] = previously_selected
    return sessions


def weekly_payg_spend_usd(
    engine: str,
    *,
    codex_payg_provider: str = "",
    now: datetime.datetime | None = None,
    claude_home: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    state_root: pathlib.Path | None = None,
) -> float:
    if engine not in ENGINES or (engine == "codex" and not codex_payg_provider):
        return 0.0
    if not session_registry.registry_directory(state_root).is_dir():
        return 0.0
    start = week_start_jst(now)
    end = start + datetime.timedelta(days=7)
    start_ts = start.timestamp()
    recent_records = session_record_paths.recently_updated_session_ids(
        engine, start_ts, claude_home=claude_home, codex_home=codex_home
    )
    session_ids = _payg_sessions(
        engine=engine,
        codex_payg_provider=codex_payg_provider,
        start_ts=start_ts,
        state_root=state_root,
        recent_records=recent_records,
    )
    locator = session_record_paths.RecordLocator(claude_home=claude_home, codex_home=codex_home, state_root=state_root)
    records: dict[pathlib.Path, bool] = {}
    for session_id, previously_selected in session_ids.items():
        found = locator.find(session_id)
        if found is None or found.engine != engine:
            continue
        for path in found.paths:
            try:
                resolved = path.resolve()
                recently_updated = resolved.stat().st_mtime >= start_ts
            except OSError:
                continue
            if recently_updated or previously_selected:
                records[resolved] = records.get(resolved, False) or (previously_selected and recently_updated)
    total = 0.0
    for path, previously_counted in records.items():
        entries = _session_record_entries(path)
        if not entries:
            continue
        amount = session_cost.weekly_record_cost_usd(session_cost.CostRecord(str(path), engine, entries), start, end)
        if amount is None and previously_counted:
            amount = session_cost_records.estimate_detail_cost(
                engine,
                path,
                entries,
                include_descendants=False,
                claude_home=claude_home,
                codex_home=codex_home,
                state_root=state_root,
            ).get("known_usd")
        if isinstance(amount, (int, float)) and math.isfinite(amount) and amount > 0:
            total = math.fsum((total, float(amount)))
    return total


def _cached_weekly_spend(engine: str, codex_payg_provider: str, start: datetime.datetime) -> float:
    key = (engine, codex_payg_provider, start.timestamp())
    current = time.monotonic()
    with _spend_cache_lock:
        cached = _spend_cache.get(key)
        if cached is not None and current - cached[0] < SPEND_CACHE_SECONDS:
            return cached[1]
    used = weekly_payg_spend_usd(engine, codex_payg_provider=codex_payg_provider, now=start)
    with _spend_cache_lock:
        for stale in [cached_key for cached_key in _spend_cache if cached_key[0] == engine]:
            del _spend_cache[stale]
        _spend_cache[key] = (current, used)
    return used


def check_payg_budget(
    engine: str,
    raw_budget: str,
    *,
    codex_payg_provider: str = "",
    now: datetime.datetime | None = None,
    include_usage_when_disabled: bool = False,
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
        )
    used = (
        _cached_weekly_spend(engine, codex_payg_provider, start)
        if now is None
        else weekly_payg_spend_usd(engine, codex_payg_provider=codex_payg_provider, now=now)
    )
    unlimited = budget is None
    allowed = unlimited or (budget is not None and budget > 0.0 and used < budget)
    return PaygBudgetStatus(
        engine=engine,
        raw=normalize_budget(raw_budget),
        budget_usd=budget,
        unlimited=unlimited,
        used_usd=used,
        week_start=start,
        allowed=allowed,
    )
