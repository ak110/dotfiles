from __future__ import annotations

import dataclasses
import datetime
import json
import math
import pathlib
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from time import monotonic
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import (
    derived_index,
    model_pricing,
    session_cost,
    session_cost_records,
    session_record_paths,
    session_registry,
    state_paths,
)

JST = datetime.timezone(datetime.timedelta(hours=9))
UNLIMITED = "unlimited"
ACCOUNT_NAME_MAX_LENGTH = 64
SPEND_CACHE_SECONDS = 60.0
ENGINES = ("claude", "codex", "gemini")
_spend_cache: dict[tuple[str, str, float], _SpendSample] = {}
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
    """同じアカウント名の他端末の、自端末分の使用額と週次上限。

    `stale`は今回の取得に失敗し、`fetched_at`（UNIX時刻）に最後に取得できた値を使っていることを表す。
    pyfltr: allow-comment
    """

    host: str
    used_usd: float
    budget_usd: float | None
    unlimited: bool
    fetched_at: float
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
    """従量課金のアカウント名を前後の空白を除いて返す。空文字列はこの端末だけの枠を表す。 pyfltr: allow-comment"""
    name = raw.strip()
    if len(name) > ACCOUNT_NAME_MAX_LENGTH or any(not char.isprintable() for char in name):
        raise ValueError(
            Check.MISTAKE.explain(f"{ACCOUNT_NAME_MAX_LENGTH}文字以内の表示できる文字で指定する（空文字列でこの端末だけの枠）")
        )
    return name


def _is_payg_record(info: session_registry.ResumeInfo, *, engine: str, codex_payg_provider: str) -> bool:
    if engine == "gemini":
        return info.engine == "agy" and info.gemini_connection == "payg"
    if info.engine != engine:
        return False
    if engine == "claude":
        return info.claude_connection == "payg"
    return bool(codex_payg_provider) and info.codex_model_provider == codex_payg_provider


def _read_record(path: pathlib.Path) -> tuple[list[dict[str, Any]], bool]:
    complete = True
    entries: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    complete = False
                    continue
                if isinstance(item, dict):
                    entries.append(item)
                else:
                    complete = False
    except OSError, UnicodeError:
        return [], False
    return entries, complete


def _session_record_entries(path: pathlib.Path, *, strict: bool) -> list[dict[str, Any]]:
    entries, complete = _read_record(path)
    return entries if complete or not strict else []


def _payg_sessions(
    *,
    engine: str,
    codex_payg_provider: str,
    start_ts: float,
    state_root: pathlib.Path | None,
    recorded_ids: set[str],
) -> tuple[dict[str, bool], bool]:
    """従量課金のsessionと、登録簿の対象を全て読めたかを返す。  pyfltr: allow-comment"""
    directory = session_registry.registry_directory(state_root)
    sessions = {}
    readable = True
    for path in directory.glob("*.json"):
        session_id = path.stem
        try:
            previously_selected = path.stat().st_mtime >= start_ts
        except OSError:
            previously_selected = False
        if not previously_selected and session_id not in recorded_ids:
            continue
        try:
            resolution = session_registry.resolve(session_id, state_root=state_root)
        except OSError, ValueError:
            readable = False
            continue
        readable = readable and resolution.state is not session_registry.Resolution.UNREADABLE
        info = resolution.resume_info
        if info is not None and _is_payg_record(info, engine=engine, codex_payg_provider=codex_payg_provider):
            sessions[session_id] = previously_selected
    return sessions, readable


_FileKey = tuple[int, int] | pathlib.Path


@dataclasses.dataclass
class _PaygFiles:
    paths: dict[_FileKey, pathlib.Path] = dataclasses.field(default_factory=dict)
    aliases: dict[pathlib.Path, _FileKey] = dataclasses.field(default_factory=dict)
    mtimes: dict[_FileKey, float] = dataclasses.field(default_factory=dict)
    by_session: dict[str, set[_FileKey]] = dataclasses.field(default_factory=dict)
    sessions: dict[_FileKey, set[str]] = dataclasses.field(default_factory=dict)

    def add(self, session_id: str, path: pathlib.Path) -> None:
        try:
            resolved = path.resolve()
            condition = resolved.stat()
        except OSError:
            return
        key: _FileKey = (condition.st_dev, condition.st_ino) if condition.st_ino else resolved
        self.paths[key] = min(resolved, self.paths.get(key, resolved))
        self.aliases[resolved] = key
        self.mtimes[key] = max(condition.st_mtime, self.mtimes.get(key, condition.st_mtime))
        self.by_session.setdefault(session_id, set()).add(key)
        self.sessions.setdefault(key, set()).add(session_id)

    def groups(self) -> Iterator[tuple[set[str], set[_FileKey]]]:
        remaining = set(self.by_session)
        while remaining:
            first = remaining.pop()
            sources = {first}
            pending = [first]
            keys: set[_FileKey] = set()
            while pending:
                for key in self.by_session[pending.pop()] - keys:
                    keys.add(key)
                    connected = self.sessions[key] & remaining
                    sources.update(connected)
                    remaining.difference_update(connected)
                    pending.extend(connected)
            yield sources, keys


def _legacy_files(
    files: _PaygFiles,
    sessions: set[str],
    locator: session_record_paths.RecordLocator,
    engine: str,
    start_ts: float,
    unknown: set[_FileKey],
) -> set[_FileKey]:
    legacy: set[_FileKey] = set()
    if not unknown:
        return legacy
    for session_id in sessions:
        found = locator.find(session_id)
        if found is None or found.engine != engine:
            continue
        for path in found.paths:
            try:
                key = files.aliases.get(path.resolve())
            except OSError:
                continue
            if key is not None and key in unknown and files.mtimes[key] >= start_ts:
                legacy.add(key)
    return legacy


class _RecordLedgers(NamedTuple):
    weekly: session_cost.ChargeLedger
    legacy: session_cost.ChargeLedger | None
    """週次の明細を分けられない記録（`weekly.unseparated`）だけが持つ、旧方式の推定の明細。  pyfltr: allow-comment"""
    complete: bool
    itemized: session_cost.ChargeLedger | None
    """累計額（`cost-state`）を持つ記録だけが持つ、応答ごとの明細。  pyfltr: allow-comment"""
    readable: bool
    """壊れた行や使用量を読めない応答がなく、累計か明細で今の全額を出せるか。  pyfltr: allow-comment"""


def _record_ledgers(
    engine: str,
    paths: dict[_FileKey, pathlib.Path],
    start: datetime.datetime,
    end: datetime.datetime,
    state_root: pathlib.Path | None,
) -> dict[_FileKey, _RecordLedgers]:
    """記録ごとの週次の明細を、変わらない記録は解析し直さずに返す。

    週の判定は記録の中身の時刻で行い、ファイルの更新時刻を使わない（移動・複製した記録の週内の課金を数えない誤りを防ぐ）。
    明細は記録の内容と週の範囲だけで決まるため、エンジンと週の開始ごとの索引へ保存し、別のプロセスの集計も再利用する。
    pyfltr: allow-comment
    """
    directory = (state_paths.state_dir() if state_root is None else state_root) / "payg-budget"
    index = directory / f"{engine}-{int(start.timestamp())}.json"
    for previous in directory.glob(f"{engine}-*.json"):
        if previous != index:
            previous.unlink(missing_ok=True)
    listed = []
    for path in dict.fromkeys(paths.values()):
        try:
            listed.append((str(path), path, derived_index.identity(path.stat())))
        except OSError:
            continue

    def derive(_key: str, path: pathlib.Path) -> _RecordLedgers | None:
        entries, complete = _read_record(path)
        if not entries:
            return None
        record = session_cost.CostRecord(str(path), engine, entries)
        weekly = session_cost.weekly_record_ledger(record, start, end)
        itemized = session_cost.weekly_record_ledger(record, start, end, itemize_untimed=True) if weekly.unseparated else None
        legacy = session_cost_records.legacy_payg_ledger(engine, path, entries) if weekly.unseparated else None
        current = [entry for entry in entries if _possibly_current(entry, start, end)]
        valid = all(_valid_usage(engine, entry) for entry in current)
        if engine == "gemini":
            valid = _gemini_usage_models(current) is not None
        readable = complete and valid
        return _RecordLedgers(weekly, legacy, readable and not weekly.unseparated, itemized, readable)

    values = derived_index.refreshed(
        index, derived_index.code_version(__name__), listed, derive, _encode_ledgers, _decode_ledgers
    )
    return {key: values[str(path)] for key, path in paths.items() if str(path) in values}


def _encode_value(value: object) -> object:
    if isinstance(value, datetime.datetime):
        return {"d": value.isoformat()}
    if isinstance(value, tuple):
        return {"t": [_encode_value(item) for item in value]}
    return value


def _decode_value(value: object) -> object:
    if isinstance(value, dict):
        if "d" in value:
            return datetime.datetime.fromisoformat(value["d"])
        return tuple(_decode_value(item) for item in value["t"])
    return value


def _encode_ledger(ledger: session_cost.ChargeLedger) -> list[Any]:
    return [
        [[_encode_value(key), _encode_value(moment), amount] for key, (moment, amount) in ledger.charges.items()],
        [_encode_value(key) for key in ledger.covered],
        _encode_value(ledger.snapshot),
        ledger.unseparated,
    ]


def _decode_identity(value: object) -> tuple[object, ...]:
    decoded = _decode_value(value)
    if not isinstance(decoded, tuple):
        raise ValueError(f"明細の識別子が組ではない: {value!r}")
    return decoded


def _moment(value: object) -> datetime.datetime | None:
    if value is not None and not isinstance(value, datetime.datetime):
        raise ValueError(f"明細の時刻が日時ではない: {value!r}")
    return value


def _decode_snapshot(value: object) -> tuple[datetime.datetime | None, float] | None:
    if value is None:
        return None
    moment, amount = _decode_identity(value)
    if not isinstance(amount, int | float):
        raise ValueError(f"明細の金額が数ではない: {value!r}")
    return _moment(moment), float(amount)


def _decode_ledger(fields: list[Any]) -> session_cost.ChargeLedger:
    charges, covered, snapshot, unseparated = fields
    return session_cost.ChargeLedger(
        {_decode_identity(key): (_moment(_decode_value(when)), float(value)) for key, when, value in charges},
        {_decode_identity(key) for key in covered},
        _decode_snapshot(snapshot),
        bool(unseparated),
    )


def _encode_ledgers(ledgers: _RecordLedgers) -> list[Any]:
    return [
        _encode_ledger(ledgers.weekly),
        None if ledgers.legacy is None else _encode_ledger(ledgers.legacy),
        ledgers.complete,
        None if ledgers.itemized is None else _encode_ledger(ledgers.itemized),
        ledgers.readable,
    ]


def _decode_ledgers(fields: list[Any]) -> _RecordLedgers:
    weekly, legacy, complete, itemized, readable = fields
    return _RecordLedgers(
        _decode_ledger(weekly),
        None if legacy is None else _decode_ledger(legacy),
        complete,
        None if itemized is None else _decode_ledger(itemized),
        readable,
    )


def _weekly_group_amount(weekly: list[session_cost.ChargeLedger], legacy: list[session_cost.ChargeLedger]) -> float:
    selected = {ledger.snapshot for ledger in legacy if ledger.snapshot is not None}
    if not selected:
        newest = max(
            (ledger.snapshot for ledger in weekly if ledger.snapshot is not None and ledger.snapshot[0] is not None),
            key=lambda snapshot: (snapshot[0] or datetime.datetime.min.replace(tzinfo=datetime.UTC), snapshot[1]),
            default=None,
        )
        if newest is not None:
            selected.add(newest)

    covered = {key for ledger in [*legacy, *weekly] if ledger.snapshot in selected for key in ledger.covered}
    legacy_charges: dict[tuple[object, ...], float] = {}
    for ledger in legacy:
        for key, (_, amount) in ledger.charges.items():
            legacy_charges[key] = max(legacy_charges.get(key, amount), amount)
    weekly_charges: dict[tuple[object, ...], tuple[datetime.datetime, float]] = {}
    for ledger in weekly:
        for key, (moment, amount) in ledger.charges.items():
            if moment is not None and (key not in weekly_charges or (moment, amount) > weekly_charges[key]):
                weekly_charges[key] = (moment, amount)
    individual = {key: amount for key, (_, amount) in weekly_charges.items()} | legacy_charges
    return math.fsum(
        [*(amount for _, amount in selected), *(amount for key, amount in individual.items() if key not in covered)]
    )


type Window = tuple[datetime.datetime, datetime.datetime | None]


def _outside_windows(ledger: session_cost.ChargeLedger, windows: tuple[Window, ...]) -> session_cost.ChargeLedger:
    if not windows:
        return ledger
    return dataclasses.replace(
        ledger,
        charges={
            key: (moment, amount)
            for key, (moment, amount) in ledger.charges.items()
            if moment is None or not any(start <= moment and (end is None or moment < end) for start, end in windows)
        },
    )


class Tracked(NamedTuple):
    """1つのsessionで、財布が実績として別に数えている期間と、その今週の合計額。  pyfltr: allow-comment"""

    windows: tuple[Window, ...] = ()
    posted_usd: float = 0.0


class SessionSpend(NamedTuple):
    """記録を共有するsessionの組の、財布の実績と重ならない使用額と、全ての記録を読めたか。  pyfltr: allow-comment"""

    sessions: tuple[str, ...]
    usd: float
    readable: bool


@dataclasses.dataclass
class _Measurement:
    complete: bool = False


@dataclasses.dataclass
class UntrackedSpend:
    """財布の実績と重ねずに数えた使用額の内訳。  pyfltr: allow-comment"""

    tracked: Mapping[str, Tracked]
    groups: list[SessionSpend] = dataclasses.field(default_factory=list)
    complete: bool = False
    """登録簿を全て読めて、対象の全sessionの記録を読めたか。  pyfltr: allow-comment"""


def weekly_payg_spend_usd(
    engine: str,
    *,
    codex_payg_provider: str = "",
    now: datetime.datetime | None = None,
    claude_home: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    state_root: pathlib.Path | None = None,
    untracked: UntrackedSpend | None = None,
    measurement: _Measurement | None = None,
) -> float:
    """今週の従量課金の推定使用額を返す。

    返す額は、財布が別に数えるturnも含む全額である。`untracked`を渡すと、財布の実績と重ならない額をsessionの組ごとに記す。
    pyfltr: allow-comment
    """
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
    session_ids, registry_readable = _payg_sessions(
        engine=engine,
        codex_payg_provider=codex_payg_provider,
        start_ts=start_ts,
        state_root=state_root,
        recorded_ids=set(locations),
    )
    locator = session_record_paths.RecordLocator(claude_home=claude_home, codex_home=codex_home, state_root=state_root)
    files = _PaygFiles()
    for session_id in session_ids:
        for path in locations.get(session_id, ()):
            files.add(session_id, path)
    recorded = _record_ledgers(engine, files.paths, start, end, state_root)
    if measurement is not None:
        measurement.complete = (
            session_ids.keys() == files.by_session.keys()
            and len(recorded) == len(files.paths)
            and all(item.complete for item in recorded.values())
            and any(item.weekly.charges or item.weekly.snapshot is not None for item in recorded.values())
        )
    amounts: list[float] = []
    for sessions, keys in files.groups():
        ledgers = {key: recorded[key] for key in keys if key in recorded}
        eligible = {session_id for session_id in sessions if session_ids[session_id]}
        legacy = _legacy_files(
            files, eligible, locator, engine, start_ts, {key for key, ledger in ledgers.items() if ledger.weekly.unseparated}
        )
        amount = _weekly_group_amount(
            [ledger.weekly for ledger in ledgers.values() if not ledger.weekly.unseparated],
            [ledger for key in legacy if (ledger := ledgers[key].legacy) is not None],
        )
        amounts.append(amount)
        if untracked is not None:
            tracked = [untracked.tracked.get(session_id, Tracked()) for session_id in sessions]
            windows = tuple(window for item in tracked for window in item.windows)
            # 累計はturnごとに分けられないため、実績の合計を引く。  pyfltr: allow-comment
            # 実績だけに含まれる額（サブエージェント）を引きすぎないよう、期間の外の明細を下回らせない。  pyfltr: allow-comment
            outside = _weekly_group_amount(
                [_outside_windows(ledger.itemized or ledger.weekly, windows) for ledger in ledgers.values()], []
            )
            rest = amount - math.fsum(item.posted_usd for item in tracked) if windows else amount
            untracked.groups.append(
                SessionSpend(
                    tuple(sorted(sessions)),
                    max(0.0, rest, outside),
                    len(ledgers) == len(keys) and all(ledger.readable for ledger in ledgers.values()),
                )
            )
    if untracked is not None:
        untracked.complete = (
            registry_readable
            and session_ids.keys() == files.by_session.keys()
            and all(group.readable for group in untracked.groups)
        )
    return math.fsum(amounts)


def _possibly_current(entry: dict[str, Any], start: datetime.datetime, end: datetime.datetime) -> bool:
    try:
        moment = datetime.datetime.fromisoformat(entry.get("timestamp", ""))
    except TypeError, ValueError:
        return True
    return moment.tzinfo is None or start <= moment < end


def _valid_usage(engine: str, entry: dict[str, Any]) -> bool:
    if engine == "claude" and entry.get("type") == "assistant":
        message = entry.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        keys = model_pricing.TOKEN_COMPONENTS
    elif engine == "codex" and entry.get("type") == "event_msg":
        payload = entry.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            return True
        info = payload.get("info")
        if not isinstance(info, dict):
            return True
        usage = info.get("last_token_usage") or info.get("total_token_usage")
        keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    else:
        return True
    return (
        isinstance(usage, dict)
        and any(key in usage for key in keys)
        and all(type(usage[key]) is int and usage[key] >= 0 for key in keys if key in usage)
    )


def _codex_measured_zero(entry: dict[str, Any]) -> datetime.datetime | None:
    payload = entry.get("payload")
    if entry.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    usage = info.get("last_token_usage") if isinstance(info, dict) else None
    if (
        not isinstance(usage, dict)
        or not {"input_tokens", "output_tokens"} <= usage.keys()
        or any(type(n) is not int or n != 0 for n in usage.values())
    ):
        return None
    stamp = entry.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def session_charges_usd(
    engine: str,
    session_id: str,
    start: datetime.datetime,
    end: datetime.datetime,
    *,
    claude_home: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
) -> dict[datetime.date, float] | None:
    """1つのsessionの期間内の従量の明細を、JSTの週（日曜日）ごとの金額で返す。

    記録が無い、時刻か単価の分からない明細がある、累計値でしか分けられない場合はNoneを返し、0と区別する。
    Claudeは親とサブエージェントの会話の記録を読み、期間内に課金される応答が無ければ空の辞書を返す。
    pyfltr: allow-comment
    """
    try:
        if engine == "claude":
            parents = session_record_paths.find_claude_records(session_id, claude_home=claude_home)
            # 同じ会話のサブエージェントの応答も、そのturnの従量課金に含める。  pyfltr: allow-comment
            paths = tuple(
                path
                for parent in parents
                for path in (
                    parent,
                    *sorted((parent.parent / parent.stem / "subagents").glob(f"*{session_record_paths.RECORD_SUFFIX}")),
                )
            )
        elif engine == "gemini":
            paths = tuple(path for name, path in session_record_paths.payg_record_paths(engine) if name == session_id)
        elif engine == "codex":
            paths = session_record_paths.find_codex_records(session_id, codex_home=codex_home)
        else:
            return None
    except OSError:
        return None
    if not paths:
        return None
    records = [(path, _session_record_entries(path, strict=True)) for path in paths]
    if any(not entries or not all(_valid_usage(engine, entry) for entry in entries) for _, entries in records):
        return None
    if engine == "gemini" and not all(_gemini_usage_models(entries) for _, entries in records):
        return None
    charges: dict[tuple[object, ...], tuple[datetime.datetime, float]] = {}
    week = week_start_jst(start)
    while week < end:
        following = week + datetime.timedelta(days=7)
        for path, entries in records:
            ledger = session_cost.weekly_record_ledger(
                session_cost.CostRecord(str(path), engine, entries), week, following, itemize_untimed=True
            )
            snapshot = ledger.snapshot
            if ledger.unseparated or (snapshot is not None and (snapshot[0] is None or snapshot[0] >= start)):
                return None
            for key, (moment, amount) in ledger.charges.items():
                if moment is not None and start <= moment < end:
                    charges[key] = (moment, amount)
        week = following
    if not charges and engine == "codex":
        for _, entries in records:
            for entry in entries:
                if (moment := _codex_measured_zero(entry)) is not None and start <= moment < end:
                    return {week_start_jst(moment).date(): 0.0}
    if not charges:
        # Claudeは全ての応答が時刻と単価を持つと確かめた上で、期間内の応答が無いことを0件の明細で返す。  pyfltr: allow-comment
        return {} if engine == "claude" else None
    weeks: dict[datetime.date, list[float]] = {}
    for moment, amount in charges.values():
        weeks.setdefault(week_start_jst(moment).date(), []).append(amount)
    return {week: math.fsum(amounts) for week, amounts in weeks.items()}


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


def _cached_weekly_spend(
    engine: str, codex_payg_provider: str, start: datetime.datetime, measurement: _Measurement | None = None
) -> tuple[float, float]:
    key = (engine, codex_payg_provider, start.timestamp())
    current = monotonic()
    with _spend_cache_lock:
        cached = _spend_cache.get(key)
        if cached is not None and current - cached.measured_at < SPEND_CACHE_SECONDS:
            if measurement is not None:
                measurement.complete = cached.complete
            return cached.estimate(current)
    evidence = measurement or _Measurement()
    used = weekly_payg_spend_usd(engine, codex_payg_provider=codex_payg_provider, now=start, measurement=evidence)
    sample = _spend_sample(used, current, time.time() - start.timestamp(), cached)._replace(complete=evidence.complete)
    with _spend_cache_lock:
        for stale in [cached_key for cached_key in _spend_cache if cached_key[0] == engine]:
            del _spend_cache[stale]
        _spend_cache[key] = sample
    return sample.estimate(monotonic())


def _limit(budget_usd: float | None, unlimited: bool) -> float:
    return math.inf if unlimited or budget_usd is None else budget_usd


def with_peers(status: PaygBudgetStatus, peers: list[PeerUsage], missing: tuple[str, ...]) -> PaygBudgetStatus:
    """同じアカウント名の他端末の使用額を合算し、アカウントで1つの上限と比べた判定を返す。

    上限は全端末の設定値の最小値とし、どの端末も同じ合計と同じ上限で判定する。
    今回取得できなかった端末は最後に取得できた値（`stale`）で合算し、取得できない間に禁止が許可へ変わらないようにする。
    一度も取得できていない端末（`missing`）は合算せず、新規開始の判定へ未確認として渡す。
    pyfltr: allow-comment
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
        own_used_usd=status.used_usd,
        shared_hosts=tuple(peer.host for peer in peers),
        stale_hosts=tuple((peer.host, peer.fetched_at) for peer in peers if peer.stale),
        missing_hosts=missing,
        budget_settings=settings,
        allowed=not status.reason and (unlimited or (budget is not None and budget > 0.0 and used < budget)),
    )


UNREADABLE_GEMINI_RESPONSE = "agyの記録に、使用量か単価を読めない応答があります。"
NO_GEMINI_RECORD = "agyの記録から単価のあるモデルの使用量を確認できません。"


def _gemini_usage_models(entries: list[dict[str, Any]]) -> set[str] | None:
    """応答のモデルを返す。応答が無ければ空、使用量・時刻・単価を読めない応答があればNoneを返す。 pyfltr: allow-comment"""
    models: set[str] = set()
    for entry in entries:
        body = entry.get("step_update", entry)
        if not isinstance(body, dict) or body.get("type", body.get("step_type")) not in ("agent_response", "PLANNER_RESPONSE"):
            continue
        model = body.get("model")
        usage = body.get("usage", body)
        if (
            not isinstance(model, str)
            or not model.startswith("gemini-")
            or model not in model_pricing.MODEL_PRICES
            or not isinstance(usage, dict)
            or not all(type(usage.get(key)) is int and usage[key] >= 0 for key in ("input_tokens", "output_tokens"))
            or type(usage.get("cache_read_tokens", 0)) is not int
            or usage.get("cache_read_tokens", 0) < 0
            or not isinstance(entry.get("timestamp"), str)
        ):
            return None
        try:
            datetime.datetime.fromisoformat(entry["timestamp"])
        except ValueError:
            return None
        models.add(model)
    return models


_gemini_files: dict[pathlib.Path, tuple[list[int], Any]] = {}


def _read_unless_unchanged[T](path: pathlib.Path, read: Callable[[], T]) -> T:
    """前回と同じファイルなら、読み取った結果を使い直す。

    `atk serve`の設定画面は30秒ごとに`gemini_models`を照会するため、変わらない全件の読み直しが常時の負荷になる。
    pyfltr: allow-comment
    """
    try:
        stamp = derived_index.identity(path.stat())
    except OSError:
        return read()
    kept = _gemini_files.get(path)
    if kept is None or kept[0] != stamp:
        kept = _gemini_files[path] = (stamp, read())
    return kept[1]


def _is_gemini_payg(session_id: str) -> bool:
    info = session_registry.resolve(session_id).resume_info
    return info is not None and _is_payg_record(info, engine="gemini", codex_payg_provider="")


def _is_terminal(session_id: str) -> bool:
    """終了の推定はプロセスの生死で変わり、登録簿のファイルは変わらないため、毎回調べる。  pyfltr: allow-comment"""
    return session_registry.resolve(session_id).state == session_registry.Resolution.TERMINAL


def gemini_models() -> tuple[frozenset[str], str]:
    """単価があり、応答の時刻と使用量を読めたモデルだけを返す。未計測の今週の従量分を0とみなさない。 pyfltr: allow-comment"""
    if not any(name.startswith("gemini-") for name in model_pricing.MODEL_PRICES):
        return frozenset(), "Geminiのモデル単価がないため従量課金を使えません。"
    measured: set[str] = set()
    recorded: set[str] = set()
    unreadable = False
    start = week_start_jst().timestamp()
    try:
        for session_id, path in session_record_paths.payg_record_paths("gemini"):
            models = _read_unless_unchanged(
                path, lambda path=path: _gemini_usage_models(_session_record_entries(path, strict=True))
            )
            if models is None:
                unreadable = True
            elif models:
                measured.update(models)
                recorded.add(session_id)
        for path in session_registry.registry_directory().glob("*.json"):
            if path.stem in recorded or path.stat().st_mtime < start:
                continue
            if _read_unless_unchanged(path, lambda path=path: _is_gemini_payg(path.stem)) and _is_terminal(path.stem):
                return frozenset(), "agyの従量課金の使用量またはモデル単価を確認できません。"
    except OSError, ValueError:
        return frozenset(), "agyの使用量を取得できません。"
    if measured:
        return frozenset(measured), ""
    if unreadable:
        return frozenset(), UNREADABLE_GEMINI_RESPONSE
    return frozenset(), NO_GEMINI_RECORD


def display_fields(status: PaygBudgetStatus, *, key_configured: bool) -> DisplayFields:
    """丸め前の実績と計測の有無を区別し、対処できる理由だけを画面に渡す。 pyfltr: allow-comment"""
    gemini = status.engine == "gemini"
    known = status.usage_measured and not status.reason and (not gemini or key_configured)
    fields: DisplayFields = {}
    if gemini and not key_configured:
        fields["key_configured"] = False
    if round(status.used_usd, 4) == 0:
        fields["usage_state"] = "positive" if status.used_usd > 0 else "zero" if known else "unknown"
    if status.reason and not (gemini and status.reason in (NO_GEMINI_RECORD, UNREADABLE_GEMINI_RESPONSE)):
        fields["reason"] = status.reason
    return fields


def check_payg_budget(
    engine: str,
    raw_budget: str,
    *,
    codex_payg_provider: str = "",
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
        _cached_weekly_spend(engine, codex_payg_provider, start, measurement)
        if now is None
        else (weekly_payg_spend_usd(engine, codex_payg_provider=codex_payg_provider, now=now, measurement=measurement), 0.0)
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
