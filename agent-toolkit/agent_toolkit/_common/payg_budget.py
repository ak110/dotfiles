from __future__ import annotations

import dataclasses
import datetime
import json
import math
import pathlib
import threading
import time
from collections.abc import Callable, Mapping
from time import monotonic
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import (
    agents_db,
    derived_index,
    model_pricing,
    payg_ledgers,
    registry_index,
    session_cost,
    session_record_paths,
    session_registry,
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


class _Registration(NamedTuple):
    """登録簿のファイル1件のうち、従量課金かの判定に使う値。起動の依頼文などは持ち続けない。  pyfltr: allow-comment"""

    readable: bool
    engine: str = ""
    claude_connection: str | None = None
    gemini_connection: str | None = None
    codex_model_provider: str | None = None


def _registration(path: pathlib.Path, state_root: pathlib.Path | None) -> _Registration:
    """ファイルの中身だけで決まる値を返す。プロセスの生死で変わる終了の判定は含めない。  pyfltr: allow-comment"""

    def read() -> tuple[_Registration, bool]:
        opened = True

        def load(source: pathlib.Path) -> object:
            nonlocal opened
            try:
                return json.loads(source.read_text(encoding="utf-8"))
            except OSError:
                opened = False
                raise

        resolution = session_registry.resolve(path.stem, state_root=state_root, load_payload=load)
        readable = resolution.phase is not session_registry.Phase.UNREADABLE
        info = resolution.resume_info
        if info is None:
            return _Registration(readable), opened
        return _Registration(
            readable, info.engine, info.claude_connection, info.gemini_connection, info.codex_model_provider
        ), opened

    return _read_unless_unchanged(path, read)


def _is_payg_record(info: _Registration, *, engine: str, codex_payg_provider: str) -> bool:
    if engine == "gemini":
        return info.engine == "agy" and info.gemini_connection == "payg"
    if info.engine != engine:
        return False
    if engine == "claude":
        return info.claude_connection == "payg"
    return bool(codex_payg_provider) and info.codex_model_provider == codex_payg_provider


def _session_record_entries(path: pathlib.Path, *, strict: bool) -> list[dict[str, Any]]:
    entries, complete = payg_ledgers.read_record(path)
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
    try:
        paths = list(directory.glob("*.json"))
    except OSError:
        return sessions, False
    for path in paths:
        session_id = path.stem
        try:
            previously_selected = path.stat().st_mtime >= start_ts
        except FileNotFoundError:
            continue
        except OSError:
            readable = False
            continue
        if not previously_selected and session_id not in recorded_ids:
            continue
        try:
            info = _registration(path, state_root)
        except OSError, ValueError:
            readable = False
            continue
        readable = readable and info.readable
        if _is_payg_record(info, engine=engine, codex_payg_provider=codex_payg_provider):
            sessions[session_id] = previously_selected
    for session_id, updated_at, info in _runner_registrations(state_root):
        selected = updated_at >= start_ts
        if (selected or session_id in recorded_ids) and _is_payg_record(
            info, engine=engine, codex_payg_provider=codex_payg_provider
        ):
            sessions[session_id] = selected
    return sessions, readable


def _runner_registrations(state_root: pathlib.Path | None) -> list[tuple[str, float, _Registration]]:
    """runnerの担当の会話のIDと、最後の更新の時刻と、使っている接続を返す。  pyfltr: allow-comment

    交代の前の会話の接続は残らないため、今の会話と同じとみなす。
    """
    found: list[tuple[str, float, _Registration]] = []
    for conversation in registry_index.runner_conversations(state_root):
        resolution = session_registry.resolve_conversation(conversation, state_root=state_root)
        info = resolution.resume_info
        if info is None or resolution.recorded_at is None:
            continue
        registration = _Registration(
            True, info.engine, info.claude_connection, info.gemini_connection, info.codex_model_provider
        )
        found.append((conversation, datetime.datetime.fromisoformat(resolution.recorded_at).timestamp(), registration))
    return found


class Tracked(NamedTuple):
    """1つのsessionで、財布が実績として別に数えている期間と、その今週の合計額。  pyfltr: allow-comment"""

    windows: tuple[payg_ledgers.Window, ...] = ()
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
    if not session_registry.registry_directory(state_root).is_dir() and not agents_db.exists(state_root):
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
    files = payg_ledgers.PaygFiles()
    for session_id in session_ids:
        for path in locations.get(session_id, ()):
            files.add(session_id, path)
    recorded = payg_ledgers.record_ledgers(engine, files.paths, start, end, state_root)
    located = files.located()
    if measurement is not None:
        measurement.complete = (
            registry_readable
            and session_ids.keys() == located
            and len(recorded) == len(files.paths)
            and all(item.complete for item in recorded.values())
            and (not session_ids or any(item.weekly.charges or item.weekly.snapshot is not None for item in recorded.values()))
        )
    amounts: list[float] = []
    for sessions, keys in files.groups():
        ledgers = {key: recorded[key] for key in keys if key in recorded}
        eligible = {session_id for session_id in sessions if session_ids[session_id]}
        legacy = payg_ledgers.legacy_files(
            files, eligible, locator, engine, start_ts, {key for key, ledger in ledgers.items() if ledger.weekly.unseparated}
        )
        own = {key: ledger for key, ledger in ledgers.items() if key not in files.nested}
        nested = [ledger.weekly for key, ledger in ledgers.items() if key in files.nested]
        amount = payg_ledgers.weekly_group_amount(
            [ledger.weekly for ledger in own.values() if not ledger.weekly.unseparated],
            [ledger for key in legacy if (ledger := ledgers[key].legacy) is not None],
            nested,
        )
        amounts.append(amount)
        if untracked is not None:
            tracked = [untracked.tracked.get(session_id, Tracked()) for session_id in sessions]
            windows = tuple(window for item in tracked for window in item.windows)
            # 累計はturnごとに分けられないため、実績の合計を引く。  pyfltr: allow-comment
            # 累計と明細の差で引きすぎないよう、期間の外の明細を下回らせない。  pyfltr: allow-comment
            outside = payg_ledgers.weekly_group_amount(
                [payg_ledgers.outside_windows(ledger.itemized or ledger.weekly, windows) for ledger in own.values()],
                [],
                [payg_ledgers.outside_windows(ledger, windows) for ledger in nested],
            )
            rest = amount - math.fsum(item.posted_usd for item in tracked) if windows else amount
            untracked.groups.append(
                SessionSpend(
                    tuple(sorted(sessions)),
                    max(0.0, rest, outside),
                    sessions <= located and len(ledgers) == len(keys) and all(ledger.readable for ledger in ledgers.values()),
                )
            )
    if untracked is not None:
        untracked.complete = (
            registry_readable and session_ids.keys() == located and all(group.readable for group in untracked.groups)
        )
    return math.fsum(amounts)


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
                    *sorted(
                        (parent.parent / parent.stem / session_record_paths.SUBAGENT_DIRECTORY).glob(
                            f"*{session_record_paths.RECORD_SUFFIX}"
                        )
                    ),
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
    if any(not entries or not all(payg_ledgers.valid_usage(engine, entry) for entry in entries) for _, entries in records):
        return None
    if engine == "gemini" and not all(payg_ledgers.gemini_usage_models(entries) for _, entries in records):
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
                if (moment := payg_ledgers.codex_measured_zero(entry)) is not None and start <= moment < end:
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


_unchanged_files: dict[pathlib.Path, tuple[list[int], Any]] = {}


def _read_unless_unchanged[T](path: pathlib.Path, read: Callable[[], tuple[T, bool]]) -> T:
    """前回と同じファイルなら、読み取った結果を使い直す。

    `read`は、値と、ファイルを開けたかを返す。開けなかった結果を残すと、ファイルが変わらない限り誤った使用額が続くため、
    次の照会で読み直す。開けたが内容が壊れているファイルは、変わるまで同じ結果になるため使い直す。

    `atk serve`の設定画面は30秒ごとに使用額と`gemini_models`を照会するため、変わらない全件の読み直しが常時の負荷になる。
    1つのファイルから読む値は、呼び出し元によらず1種類にする。
    pyfltr: allow-comment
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


def _is_terminal(session_id: str) -> bool:
    """終了の推定はプロセスの生死で変わり、登録簿のファイルは変わらないため、毎回調べる。  pyfltr: allow-comment"""
    return session_registry.resolve_conversation(session_id).phase in session_registry.END_PHASES


def _gemini_record_models(path: pathlib.Path) -> tuple[set[str] | None, bool]:
    entries, complete = payg_ledgers.read_record(path)
    # 開けなかった記録は1件も返らない。一部の行が壊れた記録は、変わるまで同じ結果になる。  pyfltr: allow-comment
    return payg_ledgers.gemini_usage_models(entries if complete else []), complete or bool(entries)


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
            models = _read_unless_unchanged(path, lambda path=path: _gemini_record_models(path))
            if models is None:
                unreadable = True
            elif models:
                measured.update(models)
                recorded.add(session_id)
        for path in session_registry.registry_directory().glob("*.json"):
            if path.stem in recorded or path.stat().st_mtime < start:
                continue
            if _is_payg_record(_registration(path, None), engine="gemini", codex_payg_provider="") and _is_terminal(path.stem):
                return frozenset(), "agyの従量課金の使用量またはモデル単価を確認できません。"
        for session_id, updated_at, info in _runner_registrations(None):
            if session_id in recorded or updated_at < start:
                continue
            if _is_payg_record(info, engine="gemini", codex_payg_provider="") and _is_terminal(session_id):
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
