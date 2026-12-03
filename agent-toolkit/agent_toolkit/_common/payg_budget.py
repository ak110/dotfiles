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
    recorded_ids: set[str],
) -> dict[str, bool]:
    directory = session_registry.registry_directory(state_root)
    sessions = {}
    for path in directory.glob("*.json"):
        session_id = path.stem
        if session_id not in recorded_ids:
            continue
        try:
            previously_selected = path.stat().st_mtime >= start_ts
        except OSError:
            previously_selected = False
        try:
            resolution = session_registry.resolve(session_id, state_root=state_root)
        except OSError, ValueError:
            continue
        info = resolution.resume_info
        if info is not None and _is_payg_record(info, engine=engine, codex_payg_provider=codex_payg_provider):
            sessions[session_id] = previously_selected
    return sessions


def _contains_prefix(left: session_cost.CostRecord, right: session_cost.CostRecord) -> bool:
    return len(left.entries) >= len(right.entries) and all(a == b for a, b in zip(left.entries, right.entries, strict=False))


def _weekly_path_amounts(
    records: dict[pathlib.Path, session_cost.CostRecord],
    amounts: dict[pathlib.Path, float | None],
    legacy: set[pathlib.Path],
) -> list[float]:
    unknown = [records[path] for path in legacy if amounts.get(path) is None and path in records]
    distinct: list[pathlib.Path] = []
    known = (path for path, amount in amounts.items() if amount is not None)
    for path in sorted(known, key=lambda path: -len(records[path].entries)):
        record = records[path]
        if any(_contains_prefix(records[previous], record) for previous in distinct):
            continue
        if any(_contains_prefix(previous, record) or _contains_prefix(record, previous) for previous in unknown):
            continue
        distinct.append(path)
    return [amount for path in distinct if (amount := amounts[path]) is not None]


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
    locations: dict[str, list[pathlib.Path]] = {}
    for session_id, path in session_record_paths.payg_record_paths(engine, claude_home=claude_home, codex_home=codex_home):
        locations.setdefault(session_id, []).append(path)
    session_ids = _payg_sessions(
        engine=engine,
        codex_payg_provider=codex_payg_provider,
        start_ts=start_ts,
        state_root=state_root,
        recorded_ids=set(locations),
    )
    locator = session_record_paths.RecordLocator(claude_home=claude_home, codex_home=codex_home, state_root=state_root)
    amounts: list[float] = []
    seen: set[pathlib.Path] = set()
    for session_id, previously_selected in session_ids.items():
        records: dict[pathlib.Path, session_cost.CostRecord] = {}
        for path in locations[session_id]:
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            if entries := _session_record_entries(resolved):
                records[resolved] = session_cost.CostRecord(str(resolved), engine, entries)
        weekly = {path: session_cost.weekly_record_cost_usd(record, start, end) for path, record in records.items()}
        legacy: set[pathlib.Path] = set()
        if previously_selected and any(amount is None for amount in weekly.values()):
            found = locator.find(session_id)
            if found is not None and found.engine == engine:
                for path in found.paths:
                    try:
                        resolved = path.resolve()
                        if resolved in records and resolved.stat().st_mtime >= start_ts:
                            legacy.add(resolved)
                    except OSError:
                        continue
        amounts.extend(_weekly_path_amounts(records, weekly, legacy))
        for path in legacy:
            if weekly[path] is not None:
                continue
            amount = session_cost_records.estimate_detail_cost(
                engine,
                path,
                records[path].entries,
                include_descendants=False,
                claude_home=claude_home,
                codex_home=codex_home,
                state_root=state_root,
            ).get("known_usd")
            if isinstance(amount, (int, float)) and math.isfinite(amount) and amount > 0:
                amounts.append(float(amount))
    return math.fsum(amounts)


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
