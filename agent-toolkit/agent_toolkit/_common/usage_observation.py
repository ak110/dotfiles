from __future__ import annotations

import contextlib
import json
import math
import os
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard, overload

from agent_toolkit._common import claude_usage_limit, file_lock, sqlite_sync, state_paths, usage_consumption

CREDIT_SHORTAGE_TTL_SECONDS = 60 * 60
FRESH_SECONDS = 300.0
HISTORY_SLOT_SECONDS = 1800
HISTORY_LIMIT = 30000
SAME_WINDOW_SECONDS = 600
_LONGEST_KNOWN_WINDOW_SECONDS = 7 * 86400
READ_LOCK_WAIT_SECONDS = 15.0
_READ_ATTEMPT_TIMEOUT_SECONDS = 0.5
_LOCK_RETRY_PAUSE_SECONDS = 0.05


def state_dir() -> Path:
    return state_paths.state_dir()


@dataclass(frozen=True)
class QuotaWindow:
    engine: str
    account: str
    window_id: str
    used_percent: float | None
    resets_at: float | None
    observed_at: float
    scope: str = "all"
    contract: str = ""
    duration_seconds: float | None = None
    rejected: bool = False
    group: str | None = None
    severity: str | None = None
    is_active: bool | None = None
    limit_name: str | None = None


class StoredWindow(TypedDict):
    engine: str
    account: str
    window_id: str
    used_percent: float | None
    resets_at: float | None
    observed_at: float
    scope: str
    contract: str
    duration_seconds: float | None
    rejected: bool
    group: str | None
    severity: str | None
    is_active: bool | None
    limit_name: str | None
    # 期間の途中のリセットを観測した枠だけが持つ。保存はせず、読む時に履歴から決める。 pyfltr: allow-comment(判断の理由)
    started_at: NotRequired[float]


class NormalizedWindow(StoredWindow):
    aliases: NotRequired[list[str]]


class DisplayWindow(NormalizedWindow):
    usage_observed_at: float


def stored_window(window: QuotaWindow) -> StoredWindow:
    return StoredWindow(
        engine=window.engine,
        account=window.account,
        window_id=window.window_id,
        used_percent=window.used_percent,
        resets_at=window.resets_at,
        observed_at=window.observed_at,
        scope=window.scope,
        contract=window.contract,
        duration_seconds=window.duration_seconds,
        rejected=window.rejected,
        group=window.group,
        severity=window.severity,
        is_active=window.is_active,
        limit_name=window.limit_name,
    )


class _Observation(TypedDict):
    identity: tuple[str, str, str, str, float] | list[str | float]
    window: StoredWindow
    # 同じDBを読む旧バージョンの常駐プロセスは、この2つの欄がないと利用枠を読めない。 pyfltr: allow-comment(判断の理由)
    setting: str
    rate: None
    last_observed_at: NotRequired[float]


class _History(TypedDict):
    observations: list[_Observation]
    latest: dict[str, _Observation]


class Snapshot(TypedDict):
    windows: list[StoredWindow]
    current_windows: list[StoredWindow]
    last_observed_at: float | None
    history: NotRequired[list[StoredWindow]]


def _valid(value: object) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# 旧バージョンの書き手が同じDBへ列を数えて書くため、使わなくなった列（target・run・ordinal・activity）も残す。
# pyfltr: allow-comment(判断の理由)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS history(
    seq INTEGER PRIMARY KEY,
    identity TEXT NOT NULL,
    target TEXT NOT NULL,
    stamp REAL NOT NULL,
    run INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    activity REAL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS history_stamp ON history(stamp);
CREATE TABLE IF NOT EXISTS latest(
    identity TEXT NOT NULL UNIQUE,
    engine TEXT NOT NULL,
    account TEXT NOT NULL,
    contract TEXT NOT NULL,
    stamp REAL NOT NULL,
    seq INTEGER NOT NULL,
    run INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS latest_engine_stamp ON latest(engine, stamp DESC);
CREATE INDEX IF NOT EXISTS latest_expiry ON latest(stamp);
CREATE TABLE IF NOT EXISTS values_store(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS metadata(context TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def claude_reset_at(value: float) -> float:
    """リセット時刻は分の境界にあり、/usageの値は1秒未満の揺れを持ち、通知は整数秒で届く。
    pyfltr: allow-comment(外部制約)
    """
    return float(round(value / 60) * 60)


def _settled(window: StoredWindow) -> StoredWindow:
    # 旧バージョンが保存した行には、拒否の有無がない。 pyfltr: allow-comment(判断の理由)
    window.setdefault("rejected", False)
    if window.get("engine") == "claude" and _valid(reset := window.get("resets_at")):
        window["resets_at"] = claude_reset_at(reset)
    return window


def _settled_row(row: _Observation) -> _Observation:
    _settled(row["window"])
    return row


@overload
def carry_claude_usage(latest: DisplayWindow, earlier: Iterable[Mapping[str, Any]]) -> DisplayWindow: ...


@overload
def carry_claude_usage(latest: dict[str, Any], earlier: Iterable[Mapping[str, Any]]) -> dict[str, Any]: ...


def carry_claude_usage(
    latest: DisplayWindow | dict[str, Any], earlier: Iterable[Mapping[str, Any]]
) -> DisplayWindow | dict[str, Any]:
    if latest.get("engine") != "claude" or latest.get("used_percent") is not None or latest.get("resets_at") is None:
        return latest
    same = [
        prior
        for prior in earlier
        if prior.get("engine") == "claude"
        and all(prior.get(field) == latest.get(field) for field in ("account", "window_id", "scope", "resets_at"))
        and prior.get("used_percent") is not None
        and prior["observed_at"] < latest["observed_at"]
    ]
    if not same:
        return latest
    prior = max(same, key=lambda row: row["observed_at"])
    return {**latest, "used_percent": prior["used_percent"], "usage_observed_at": prior["observed_at"]}


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _database_path(root: Path) -> Path:
    return root / "usage-observations.sqlite3"


class _DatabaseLockedError(ValueError):
    pass


def _is_transient_lock_error(error: sqlite3.Error) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return True
    if not isinstance(error, sqlite3.OperationalError):
        return False
    text = str(error).lower()
    return "database is locked" in text or "database table is locked" in text or "database schema is locked" in text


def _wrap_sqlite_error(error: sqlite3.Error) -> ValueError:
    message = f"利用枠の観測DBを開けません: {error}"
    return _DatabaseLockedError(message) if _is_transient_lock_error(error) else ValueError(message)


def _open_connection(
    target: str | Path,
    begin: Callable[[sqlite3.Connection], None],
    *,
    wait_seconds: float,
    uri: bool = False,
) -> sqlite3.Connection:
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        attempt_timeout = min(_READ_ATTEMPT_TIMEOUT_SECONDS, max(0.0, deadline - time.monotonic()))
        db: sqlite3.Connection | None = None
        try:
            db = sqlite3.connect(target, uri=uri, timeout=attempt_timeout)
            db.row_factory = sqlite3.Row
            sqlite_sync.configure(db)
            begin(db)
        except sqlite3.Error as error:
            if db is not None:
                with contextlib.suppress(sqlite3.Error):
                    db.close()
            if not _is_transient_lock_error(error) or time.monotonic() >= deadline:
                raise _wrap_sqlite_error(error) from error
            time.sleep(min(_LOCK_RETRY_PAUSE_SECONDS, max(0.0, deadline - time.monotonic())))
        else:
            return db


def _begin_read(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    # DEFERREDのBEGINは初回読取までSHAREDロックを取らないため先に読んで確定する。 pyfltr: allow-comment(外部制約)
    db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()


def _open_read_only_connection(path: Path, *, wait_seconds: float) -> sqlite3.Connection:
    # 空DB生成を防ぎつつhot journal復旧を許すためmode=rwとquery_onlyを併用する。 pyfltr: allow-comment(判断の理由)
    uri = path.absolute().as_uri() + "?mode=rw"
    return _open_connection(uri, _begin_read, wait_seconds=wait_seconds, uri=True)


def _use_wal(db: sqlite3.Connection) -> None:
    """ほかの接続がある間は切り替えられない。元の形のまま書き、次の書き込みで切り替える。 pyfltr: allow-comment(外部制約)"""
    with contextlib.suppress(sqlite3.OperationalError):
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            db.execute("PRAGMA journal_mode=WAL")


def _begin_write(db: sqlite3.Connection) -> None:
    _use_wal(db)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE")


def _open_write_connection(path: Path, *, wait_seconds: float) -> sqlite3.Connection:
    db = _open_connection(path, _begin_write, wait_seconds=wait_seconds)
    db.execute(f"PRAGMA busy_timeout={round(wait_seconds * 1000)}")
    return db


@contextmanager
def _database(
    root: Path, *, read_only: bool = False, timeout: float | None = None, path: Path | None = None
) -> Generator[sqlite3.Connection]:
    path = _database_path(root) if path is None else path
    wait_seconds = READ_LOCK_WAIT_SECONDS if timeout is None else timeout
    db = (
        _open_read_only_connection(path, wait_seconds=wait_seconds)
        if read_only
        else _open_write_connection(path, wait_seconds=wait_seconds)
    )
    try:
        with db:
            yield db
    except sqlite3.Error as error:
        raise _wrap_sqlite_error(error) from error
    finally:
        db.close()


def _query_read_only[Result](root: Path, query: Callable[[sqlite3.Connection], Result]) -> Result:
    deadline = time.monotonic() + READ_LOCK_WAIT_SECONDS
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            with _database(root, read_only=True, timeout=remaining) as db:
                return query(db)
        except _DatabaseLockedError:
            if time.monotonic() >= deadline:
                raise
            pause = min(_LOCK_RETRY_PAUSE_SECONDS, max(0.0, deadline - time.monotonic()))
            if pause > 0:
                time.sleep(pause)


def _value(db: sqlite3.Connection, name: str, fallback: Any) -> Any:
    row = db.execute("SELECT value FROM values_store WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row is not None else fallback


def _collected(db: sqlite3.Connection, value: str, source: str, order: str, parameters: tuple[object, ...] = ()) -> list[Any]:
    """sqlite3は1行を取り出すたびにGILを手放す。計算を続けるスレッドが1つあるだけで、1万行の取り出しが0.3秒から12秒に
    延びたため、全部の行を1つのJSONの配列で受け取る。 pyfltr: allow-comment(外部制約)
    """
    row = db.execute(f"SELECT json_group_array({value} ORDER BY {order}) FROM {source}", parameters).fetchone()  # noqa: S608  # 引数は全てこのモジュールの定数
    return json.loads(row[0])


def _set_value(db: sqlite3.Connection, name: str, value: Any) -> None:
    db.execute("INSERT OR REPLACE INTO values_store VALUES (?, ?)", (name, _encode(value)))


def _identity(window: StoredWindow) -> str:
    return _encode([window[field] for field in ("engine", "account", "window_id", "scope")])


def _put_latest(db: sqlite3.Connection, key: str, window: StoredWindow, seq: int, payload: str) -> None:
    db.execute(
        """INSERT INTO latest VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
           ON CONFLICT(identity) DO UPDATE SET account=excluded.account, contract=excluded.contract,
               stamp=excluded.stamp, seq=excluded.seq, run=excluded.run, ordinal=excluded.ordinal, payload=excluded.payload""",
        (key, window["engine"], window["account"], window["contract"], window["observed_at"], seq, seq, payload),
    )


def _insert(db: sqlite3.Connection, key: str, row: _Observation, seq: int) -> None:
    window = row["window"]
    payload = _encode(row)
    db.execute(
        "INSERT INTO history VALUES (?, ?, ?, ?, ?, 0, NULL, ?)",
        (seq, key, key, window["observed_at"], seq, payload),
    )
    _put_latest(db, key, window, seq, payload)


def _create_database(root: Path) -> None:
    # 読み取り側はファイルの存在を作成完了とみなすため、一時名で書いてから置き換える。
    # pyfltr: allow-comment(判断の理由)
    building = root / "usage-observations.sqlite3.creating"
    building.unlink(missing_ok=True)
    with _database(root, path=building) as db:
        for command in _SCHEMA.split(";"):
            if command.strip():
                db.execute(command)
    os.replace(building, _database_path(root))


@contextmanager
def _writer(
    *, deadline: float | None = None, root: Path | None = None, sqlite_timeout: float = READ_LOCK_WAIT_SECONDS
) -> Generator[sqlite3.Connection]:
    if root is None:
        root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    with (root / "usage-observations.lock").open("a+b") as handle:
        if deadline is None:
            file_lock.acquire_lock(handle)
        else:
            file_lock.acquire_until(handle, deadline, target=str(root / "usage-observations.lock"))
        try:
            if not _database_path(root).is_file():
                _create_database(root)
            with _database(root, timeout=sqlite_timeout) as db:
                yield db
        finally:
            file_lock.release_lock(handle)


@contextmanager
def allocation_database(root: Path, *, write: bool, best_effort: bool = False) -> Generator[sqlite3.Connection | None]:
    if write:
        if best_effort and not _database_path(root).is_file():
            yield None
            return
        if best_effort:
            stack = contextlib.ExitStack()
            try:
                db = stack.enter_context(_writer(root=root, deadline=time.monotonic(), sqlite_timeout=0.0))
            except TimeoutError, _DatabaseLockedError:
                stack.close()
                yield None
                return
            with contextlib.suppress(_DatabaseLockedError), stack:
                yield db
            return
        with _writer(root=root, deadline=None, sqlite_timeout=READ_LOCK_WAIT_SECONDS) as db:
            yield db
    elif _database_path(root).is_file():
        with _database(root, read_only=True) as db:
            yield db
    else:
        yield None


def record_credit_shortage(engine: str, observed_at: float) -> None:
    root = state_dir()
    if _database_path(root).is_file():
        existing = read_credit_shortage(engine)
        if existing is not None and observed_at <= existing:
            return
    key = f"credit_shortage:{engine}"
    with _writer(deadline=time.monotonic() + 5) as db:
        if observed_at > _value(db, key, float("-inf")):
            _set_value(db, key, observed_at)


def read_credit_shortage(engine: str) -> float | None:
    root = state_dir()
    if not _database_path(root).is_file():
        return None
    value = _query_read_only(root, lambda db: _value(db, f"credit_shortage:{engine}", None))
    return float(value) if _valid(value) else None


def record_credit_success(key: str, observed_at: float) -> None:
    name = f"credit_success:{key}"
    with _writer(deadline=time.monotonic() + _READ_ATTEMPT_TIMEOUT_SECONDS, sqlite_timeout=_READ_ATTEMPT_TIMEOUT_SECONDS) as db:
        previous = _value(db, name, None)
        if not _valid(previous) or observed_at > previous:
            _set_value(db, name, observed_at)


def read_credit_observations(key: str) -> tuple[float | None, float | None]:
    root = state_dir()
    if not _database_path(root).is_file():
        return None, None

    def query(db: sqlite3.Connection) -> tuple[float | None, float | None]:
        shortage = _value(db, f"credit_shortage:{key}", None)
        success = _value(db, f"credit_success:{key}", None)
        if shortage is not None and not _valid(shortage):
            raise ValueError("クレジット残高不足の観測時刻が不正です")
        return shortage, success if _valid(success) else None

    return _query_read_only(root, query)


def read_codex_metadata(context: str) -> dict[str, Any]:
    root = state_dir()
    if not _database_path(root).is_file():
        return {}

    def query(db: sqlite3.Connection) -> dict[str, Any]:
        row = db.execute("SELECT value FROM metadata WHERE context=?", (context,)).fetchone()
        return json.loads(row[0]) if row is not None else {}

    return _query_read_only(root, query)


def read_codex_quota(
    account: str, contract: str, window_ids: tuple[str, str], *, context: str
) -> tuple[dict[str, QuotaWindow], dict[str, Any]]:
    root = state_dir()
    if not _database_path(root).is_file():
        return {}, {}
    identities = [_encode(["codex", account, window_id, "all"]) for window_id in window_ids]

    def query(db: sqlite3.Connection) -> tuple[list[sqlite3.Row], sqlite3.Row | None]:
        rows = db.execute(
            "SELECT payload FROM latest WHERE identity IN (?, ?) AND contract=?", (*identities, contract)
        ).fetchall()
        metadata = db.execute("SELECT value FROM metadata WHERE context=?", (context,)).fetchone()
        return rows, metadata

    try:
        rows, metadata = _query_read_only(root, query)
        windows = [QuotaWindow(**json.loads(row[0])["window"]) for row in rows]
        return {window.window_id: window for window in windows}, json.loads(metadata[0]) if metadata is not None else {}
    except sqlite3.Error, OSError, KeyError, TypeError, ValueError:
        return {}, {}


def update_codex_metadata(context: str, update: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    with _writer() as db:
        row = db.execute("SELECT value FROM metadata WHERE context=?", (context,)).fetchone()
        db.execute(
            "INSERT OR REPLACE INTO metadata VALUES (?, ?)", (context, _encode(update(json.loads(row[0]) if row else {})))
        )
        db.execute(
            """DELETE FROM metadata WHERE context IN
               (SELECT context FROM metadata ORDER BY json_extract(value, '$.observed_at') DESC LIMIT -1 OFFSET 256)"""
        )


def _repeats(stored: StoredWindow, window: StoredWindow) -> bool:
    if stored["observed_at"] // HISTORY_SLOT_SECONDS != window["observed_at"] // HISTORY_SLOT_SECONDS:
        return False
    before, after = stored["resets_at"], window["resets_at"]
    tolerance = 0 if window["engine"] == "claude" else SAME_WINDOW_SECONDS
    if before != after and (before is None or after is None or abs(before - after) > tolerance):
        return False
    moving = {"observed_at": window["observed_at"], "resets_at": after}
    return {**stored, **moving} == window


def observed_windows(row: Mapping[str, Any]) -> list[StoredWindow]:
    window = _settled(row["window"])
    last = row.get("last_observed_at")
    return [window] if last is None else [window, {**window, "observed_at": last}]


def _window_key(window: StoredWindow) -> tuple[str, str, str, str]:
    kind, scope = window["window_id"], window["scope"]
    if window["engine"] == "claude":
        kind, scope = claude_usage_limit.report_window(kind, scope)
    return window["engine"], window["account"], kind, scope


def _with_starts(db: sqlite3.Connection, windows: list[StoredWindow]) -> list[StoredWindow]:
    now = time.time()
    live = [(window, reset) for window in windows if _valid(reset := window["resets_at"]) and reset > now]
    if not live:
        return windows
    keys = {_identity(window): _window_key(window) for window, _reset in live}
    earliest = min(reset - (window.get("duration_seconds") or _LONGEST_KNOWN_WINDOW_SECONDS) for window, reset in live)
    observations = defaultdict(list)
    for identity, *values in _collected(
        db,
        """json_array(identity, stamp, json_extract(payload, '$.window.window_id'), json_extract(payload, '$.window.resets_at'),
                      json_extract(payload, '$.window.used_percent'), json_extract(payload, '$.last_observed_at'))""",
        """history WHERE identity IN (SELECT value FROM json_each(?)) AND stamp >= ?
               AND json_extract(payload, '$.window.resets_at') IS NOT NULL
               AND json_extract(payload, '$.window.used_percent') IS NOT NULL""",
        "stamp, seq",
        (_encode(list(keys)), earliest),
    ):
        observations[keys[identity]].append(usage_consumption.Observation(*values))
    for window, reset in live:
        engine, account, kind, scope = _window_key(window)
        sources = [(engine, account, kind, scope)]
        # モデル別の週の枠は全体の週の枠の内数で、使っていないと自分の値からは戻りが分からない。
        # pyfltr: allow-comment(外部制約)
        if engine == "claude" and kind == "weekly_scoped":
            sources.append((engine, account, "weekly_all", "all"))
        starts = []
        for source in sources:
            # 一時的に届く別のリセット予定の値を、同じ枠の低下と取り違えない。 pyfltr: allow-comment(外部制約)
            same = [
                row
                for row in observations[source]
                if row.resets_at is not None and abs(row.resets_at - reset) <= SAME_WINDOW_SECONDS
            ]
            if (started := usage_consumption.restarted_at(same)) is not None:
                starts.append(started)
        if starts:
            window["started_at"] = max(starts)
    return windows


def with_starts(windows: list[QuotaWindow]) -> list[StoredWindow]:
    stored = [stored_window(window) for window in windows]
    root = state_dir()
    if not stored or not _database_path(root).is_file():
        return stored
    return _query_read_only(root, lambda db: _with_starts(db, stored))


def _read(*, include_history: bool | Literal["claude_usage"]) -> _History:
    root = state_dir()
    if not _database_path(root).is_file():
        return {"observations": [], "latest": {}}

    def query(db: sqlite3.Connection) -> _History:
        latest = {
            key: _settled_row(row) for key, row in _collected(db, "json_array(identity, json(payload))", "latest", "rowid")
        }
        _with_starts(db, [row["window"] for row in latest.values()])
        source = "history"
        if include_history == "claude_usage":
            source = """history WHERE json_extract(payload, '$.window.engine') = 'claude'
                        AND json_extract(payload, '$.window.used_percent') IS NOT NULL"""
        return {
            "observations": [_settled_row(row) for row in _collected(db, "json(payload)", source, "seq")]
            if include_history
            else [],
            "latest": latest,
        }

    return _query_read_only(root, query)


def latest_windows(engine: str, account: str) -> list[StoredWindow]:
    root = state_dir()
    if not _database_path(root).is_file():
        return []
    return _query_read_only(
        root,
        lambda db: _with_starts(
            db,
            [
                _settled(row["window"])
                for row in _collected(db, "json(payload)", "latest WHERE engine=? AND account=?", "rowid", (engine, account))
            ],
        ),
    )


def recent_history(engine: str, since: float) -> list[StoredWindow]:
    root = state_dir()
    if not _database_path(root).is_file():
        return []
    rows = _query_read_only(
        root,
        lambda db: _collected(db, "json(payload)", "history WHERE stamp>=?", "stamp, seq", (since,)),
    )
    windows = [window for row in rows for window in observed_windows(row)]
    return [window for window in windows if window["engine"] == engine]


def claude_weekly_history(account: str, *, observed_since: float) -> list[StoredWindow]:
    root = state_dir()
    kinds = ("weekly_all", "seven_day")
    if not _database_path(root).is_file():
        return []
    identities = tuple(_encode(["claude", account, kind, "all"]) for kind in kinds)

    def query(db: sqlite3.Connection) -> list[StoredWindow]:
        rows = _collected(
            db,
            "json(payload)",
            "history WHERE stamp>=? AND identity IN (?, ?)",
            "stamp DESC",
            (observed_since - HISTORY_SLOT_SECONDS, *identities),
        )
        windows = [window for row in rows for window in observed_windows(row)]
        windows = [window for window in windows if window["observed_at"] >= observed_since]
        return sorted(windows, key=lambda window: window["observed_at"], reverse=True)

    return _query_read_only(root, query)


def observe(windows: list[QuotaWindow]) -> None:
    if len(windows) > 10000:
        raise ValueError("1回の利用枠の観測は10000窓まで")
    cutoff = time.time() - 30 * 86400
    with _writer() as db:
        count = _value(db, "count", 0)
        seq = _value(db, "last_seq", 0)
        for window in windows:
            if window.engine not in {"claude", "codex", "agy"}:
                raise ValueError("利用枠を観測するエンジンはclaude・codex・agyのどれかを指定する")
            if not _valid(window.observed_at):
                continue
            window = replace(
                window,
                used_percent=window.used_percent if _valid(window.used_percent) and 0 <= window.used_percent <= 100 else None,
                resets_at=window.resets_at if _valid(window.resets_at) else None,
            )
            if window.engine == "claude" and window.resets_at is not None:
                window = replace(window, resets_at=claude_reset_at(window.resets_at))
            payload = stored_window(window)
            key = _identity(payload)
            previous = db.execute(
                """SELECT latest.stamp, latest.seq, history.payload AS stored
                   FROM latest LEFT JOIN history USING (seq) WHERE latest.identity=?""",
                (key,),
            ).fetchone()
            if previous is not None and window.observed_at <= previous["stamp"]:
                continue
            row: _Observation = {
                "identity": (window.engine, window.account, window.window_id, window.scope, window.observed_at),
                "window": payload,
                "setting": "",
                "rate": None,
            }
            stored = json.loads(previous["stored"]) if previous is not None and previous["stored"] else None
            if previous is not None and stored is not None and _repeats(stored["window"], payload):
                stored["last_observed_at"] = window.observed_at
                db.execute("UPDATE history SET payload=? WHERE seq=?", (_encode(stored), previous["seq"]))
                _put_latest(db, key, payload, previous["seq"], _encode(row))
                continue
            seq += 1
            count += 1
            _insert(db, key, row, seq)
        count -= db.execute("DELETE FROM history WHERE stamp < ?", (cutoff,)).rowcount
        if count > HISTORY_LIMIT:
            db.execute(
                "DELETE FROM history WHERE seq IN (SELECT seq FROM history ORDER BY seq LIMIT ?)", (count - HISTORY_LIMIT,)
            )
            count = HISTORY_LIMIT
        for engine in ("claude", "codex"):
            current = db.execute(
                "SELECT account, contract FROM latest WHERE engine=? ORDER BY stamp DESC, rowid LIMIT 1", (engine,)
            ).fetchone()
            if current is not None:
                db.execute(
                    "DELETE FROM latest WHERE stamp < ? AND engine=? AND (account, contract) != (?, ?)",
                    (cutoff, engine, *current),
                )
        if db.execute("SELECT count(*) FROM latest").fetchone()[0] > 10000:
            raise ValueError("利用枠の最終状態が10000窓を超えたため、保存せず取得不明として扱う")
        for name, value in {"count": count, "last_seq": seq}.items():
            _set_value(db, name, value)


def snapshot(*, include_history: bool | Literal["claude_usage"] = False) -> Snapshot:
    data = _read(include_history=include_history)
    rows = list(data["latest"].values())
    current: dict[str, StoredWindow] = {}
    for row in rows:
        window = row["window"]
        previous = current.get(window["engine"])
        if previous is None or previous["observed_at"] < window["observed_at"]:
            current[window["engine"]] = window
    result: Snapshot = {
        "windows": [row["window"] for row in rows],
        "current_windows": [
            row["window"]
            for row in rows
            if (row["window"]["account"], row["window"]["contract"])
            == (current[row["window"]["engine"]]["account"], current[row["window"]["engine"]]["contract"])
        ],
        "last_observed_at": max((row["window"]["observed_at"] for row in rows), default=None),
    }
    if include_history:
        result["history"] = [window for row in data["observations"] for window in observed_windows(row)]
    return result


def pacing_history(now: float) -> list[StoredWindow]:
    root = state_dir()
    since = now - 14 * 86400
    if not _database_path(root).is_file():
        return []

    def query(db: sqlite3.Connection) -> list[StoredWindow]:
        rows = _collected(
            db, "json(payload)", "history WHERE stamp BETWEEN ? AND ?", "stamp, seq", (since - HISTORY_SLOT_SECONDS, now)
        )
        windows = [window for row in rows for window in observed_windows(row)]
        windows = [window for window in windows if since <= window["observed_at"] <= now]
        return sorted(windows, key=lambda window: window["observed_at"])

    return _query_read_only(root, query)
