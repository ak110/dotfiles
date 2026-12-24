from __future__ import annotations

import contextlib
import json
import math
import os
import sqlite3
import time
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NotRequired, TypedDict, TypeGuard, cast, overload

from agent_toolkit._common import file_lock, state_paths
from agent_toolkit._common.atomic_file import atomic_write

CREDIT_SHORTAGE_TTL_SECONDS = 60 * 60
# 起動の判定が観測を新しいとみなす期間。Claude・Codex・agyで同じ値を使い、過ぎたら取り直す。  pyfltr: allow-comment
FRESH_SECONDS = 300.0
# 値が変わらない観測を履歴の1行にまとめる区切り。見積もりは、この区切りごとの消費を数える。  pyfltr: allow-comment
HISTORY_SLOT_SECONDS = 1800
# 2026-12-24の多忙なホストの記録では1日約710行になる。履歴を消す30日の分が収まる値にする。  pyfltr: allow-comment
HISTORY_LIMIT = 30000
# 同じ枠の解除予定は、観測ごとに数秒揺れる。これ以下の差は同じ枠とみなす。  pyfltr: allow-comment
SAME_WINDOW_SECONDS = 600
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
    # 同じDBを読む旧版の常駐プロセスは、この2つの欄がないと利用枠を読めない。  pyfltr: allow-comment
    setting: str
    rate: None
    # まとめた観測のうち、最後の時刻。1行が1回の観測なら持たない。旧版は読まない。  pyfltr: allow-comment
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


_FORMAT = {"format": "usage-observations.sqlite3/v1"}
# 旧版の書き手が同じDBへ列を数えて書くため、使わなくなった列（target・run・ordinal・activity）も残す。  pyfltr: allow-comment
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
    """Claudeのリセット時刻を最も近い分の境界の値にする。 pyfltr: allow-comment

    リセット時刻は分の境界にあり、/usageの値は1秒未満の揺れを持ち、通知は整数秒で届く。
    分の境界の値どうしなら、同じ枠かを完全一致で比べられる。
    """
    return float(round(value / 60) * 60)


def _settled(window: StoredWindow) -> StoredWindow:
    """保存済みの観測を、今の形にそろえる。保存から読む側は、必ずこの関数を通す。  pyfltr: allow-comment"""
    # 旧版が保存した行には、拒否の有無がない。  pyfltr: allow-comment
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
    """使用率のないClaudeの最新の観測へ、同じ枠の直前の値ありの観測の使用率と観測時刻を補う。 pyfltr: allow-comment

    同じ枠はアカウント・正規化済みの枠名・範囲・分の境界にそろえたリセット時刻の一致で判定する。補えなければlatestをそのまま返す。
    """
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


def _load_legacy(root: Path) -> dict[str, Any]:
    try:
        value = json.loads((root / "usage-observations.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        if _database_path(root).is_file():
            return _FORMAT
        return {"observations": [], "latest": {}}
    if value == _FORMAT:
        return value
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("observations"), list)
        or not isinstance(value.get("latest"), dict)
    ):
        raise ValueError("利用枠の観測保存形式が不正")
    for row in (*value["observations"], *value["latest"].values()):
        if isinstance(row, dict) and isinstance(row.get("window"), dict):
            _settled_row(row)
    return value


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
    # DEFERREDのBEGINは初回読取までSHAREDロックを取らないため先に読んで確定する。  pyfltr: allow-comment
    db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()


def _open_read_only_connection(path: Path, *, wait_seconds: float) -> sqlite3.Connection:
    # 空DB生成を防ぎつつhot journal復旧を許すためmode=rwとquery_onlyを併用する。  pyfltr: allow-comment
    uri = path.absolute().as_uri() + "?mode=rw"
    return _open_connection(uri, _begin_read, wait_seconds=wait_seconds, uri=True)


def _use_wal(db: sqlite3.Connection) -> None:
    """読み取りと書き込みが互いを待たない形へ切り替える。  pyfltr: allow-comment

    ほかの接続がある間は切り替えられない。元の形のまま書き、次の書き込みで切り替える。
    """
    with contextlib.suppress(sqlite3.OperationalError):
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            db.execute("PRAGMA journal_mode=WAL")


def _begin_write(db: sqlite3.Connection) -> None:
    _use_wal(db)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE")


def _open_write_connection(path: Path, *, wait_seconds: float) -> sqlite3.Connection:
    db = _open_connection(path, _begin_write, wait_seconds=wait_seconds)
    # WALへ切り替える前のcommitは、読み手の終わりを待つ。  pyfltr: allow-comment
    # 接続の試行ごとの短い待ちでは、長い読み取り1つで保存が失敗する。  pyfltr: allow-comment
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


def _migrate(root: Path, data: dict[str, Any], *, deadline: float | None = None) -> None:
    # 従来の観測処理は観測lockを離してから付随情報lockを取る。切替中だけ同じ順序で両方を保持する。 pyfltr: allow-comment
    with (root / "usage-settings.lock").open("a+", encoding="utf-8") as settings_lock:
        if deadline is None:
            file_lock.acquire_lock(settings_lock)
        else:
            file_lock.acquire_until(settings_lock, deadline, target=str(root / "usage-settings.lock"))
        try:
            path = root / "usage-settings.json"
            settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            # 読み取り側はファイルの存在を作成完了とみなすため、新規作成は一時名で書いてから置き換える。 pyfltr: allow-comment
            # 正式名があれば表もあるので、その場で書き換える（Windowsで開かれたファイルを置き換えない）。 pyfltr: allow-comment
            final = _database_path(root)
            building = None if final.is_file() else root / "usage-observations.sqlite3.migrating"
            if building is not None:
                building.unlink(missing_ok=True)
            with _database(root, path=building) as db:
                for command in _SCHEMA.split(";"):
                    if command.strip():
                        db.execute(command)
                db.execute("DELETE FROM history")
                db.execute("DELETE FROM latest")
                db.execute("DELETE FROM values_store")
                db.execute("DELETE FROM metadata")
                working: dict[str, _Observation] = {}
                for seq, row in enumerate(data["observations"], 1):
                    key = _identity(row["window"])
                    _insert(db, key, row, seq)
                    working[key] = row
                indexed = {item["identity"]: item for item in db.execute("SELECT * FROM latest")}
                db.execute("DELETE FROM latest")
                for row in data["latest"].values():
                    key = _identity(row["window"])
                    item = indexed.get(key)
                    seq = (
                        item["seq"]
                        if item is not None and working[key]["window"]["observed_at"] == row["window"]["observed_at"]
                        else 0
                    )
                    _put_latest(db, key, row["window"], seq, _encode(row))
                for name, value in {
                    "count": len(data["observations"]),
                    "last_seq": len(data["observations"]),
                }.items():
                    _set_value(db, name, value)
                db.executemany(
                    "INSERT INTO metadata VALUES (?, ?)",
                    ((key, _encode(value)) for key, value in settings.get("metadata", {}).items() if key.endswith(":codex")),
                )
            if building is not None:
                os.replace(building, final)
            # 観測処理が移行の前後で混在しても従来の書き手はマーカーを通して履歴を書けない必要がある。 pyfltr: allow-comment
            atomic_write(root / "usage-observations.json", _encode(_FORMAT), fsync=True)
        finally:
            file_lock.release_lock(settings_lock)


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
            legacy = _load_legacy(root)
            if legacy != _FORMAT:
                _migrate(root, legacy, deadline=deadline)
            if not _database_path(root).is_file():
                raise ValueError("切替済みの利用枠の観測DBがありません")
            with _database(root, timeout=sqlite_timeout) as db:
                yield db
        finally:
            file_lock.release_lock(handle)


@contextmanager
def allocation_database(root: Path, *, write: bool, best_effort: bool = False) -> Generator[sqlite3.Connection | None]:
    if write:
        if best_effort and (not _database_path(root).is_file() or _load_legacy(root) != _FORMAT):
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
            # WALへ切り替える前は、読み手がいる間はcommitできない。  pyfltr: allow-comment
            # できれば保存する記録で、担当の起動などを失敗させない。  pyfltr: allow-comment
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


def read_codex_metadata(context: str) -> dict[str, Any] | None:
    root = state_dir()
    if _load_legacy(root) != _FORMAT:
        return None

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
    """履歴の最後の行と同じ区切りの中で、値が変わっていない観測かを返す。  pyfltr: allow-comment"""
    if stored["observed_at"] // HISTORY_SLOT_SECONDS != window["observed_at"] // HISTORY_SLOT_SECONDS:
        return False
    before, after = stored["resets_at"], window["resets_at"]
    # Claudeの解除予定は分の境界へそろえて保存し、読む側も完全一致で同じ枠かを決める。  pyfltr: allow-comment
    tolerance = 0 if window["engine"] == "claude" else SAME_WINDOW_SECONDS
    if before != after and (before is None or after is None or abs(before - after) > tolerance):
        return False
    moving = {"observed_at": window["observed_at"], "resets_at": after}
    return {**stored, **moving} == window


def observed_windows(row: Mapping[str, Any]) -> list[StoredWindow]:
    """履歴の1行を、まとめた観測の最初と最後へ戻す。履歴を読む側は、必ずこの関数を通す。  pyfltr: allow-comment

    1行は1つの区切りの中だけをまとめる。間の観測は省いても、行の中に区切りより長い途切れはない。
    行と行の間隔は実際の観測の間隔になるため、読む側は観測の途切れをそのまま判定できる。
    """
    window = _settled(row["window"])
    last = row.get("last_observed_at")
    return [window] if last is None else [window, {**window, "observed_at": last}]


def _read(*, include_history: bool) -> _History:
    root = state_dir()
    legacy = _load_legacy(root)
    if legacy != _FORMAT:
        return cast(_History, legacy)

    def query(db: sqlite3.Connection) -> _History:
        return {
            "observations": [_settled_row(json.loads(row[0])) for row in db.execute("SELECT payload FROM history ORDER BY seq")]
            if include_history
            else [],
            "latest": {
                key: _settled_row(json.loads(payload))
                for key, payload in db.execute("SELECT identity, payload FROM latest ORDER BY rowid")
            },
        }

    return _query_read_only(root, query)


def latest_windows(engine: str, account: str) -> list[StoredWindow]:
    root = state_dir()
    legacy = _load_legacy(root)
    if legacy != _FORMAT:
        return [
            window
            for row in legacy["latest"].values()
            if (window := row["window"]).get("engine") == engine and window.get("account") == account
        ]
    return _query_read_only(
        root,
        lambda db: [
            _settled(json.loads(row[0])["window"])
            for row in db.execute("SELECT payload FROM latest WHERE engine=? AND account=?", (engine, account))
        ],
    )


def claude_weekly_history(account: str, *, observed_since: float) -> list[StoredWindow]:
    root = state_dir()
    legacy = _load_legacy(root)
    kinds = ("weekly_all", "seven_day")
    if legacy != _FORMAT:
        windows = [
            window
            for row in legacy["observations"]
            if (window := row["window"])["observed_at"] >= observed_since
            and window["engine"] == "claude"
            and window["account"] == account
            and window["window_id"] in kinds
            and window["scope"] == "all"
        ]
        return sorted(windows, key=lambda window: window["observed_at"], reverse=True)
    identities = tuple(_encode(["claude", account, kind, "all"]) for kind in kinds)

    def query(db: sqlite3.Connection) -> list[StoredWindow]:
        rows = db.execute(
            "SELECT payload FROM history WHERE stamp>=? AND identity IN (?, ?) ORDER BY stamp DESC",
            (observed_since - HISTORY_SLOT_SECONDS, *identities),
        )
        windows = [window for row in rows for window in observed_windows(json.loads(row[0]))]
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
                raise ValueError("利用枠を観測するengineはclaude・codex・agyのどれかを指定する")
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


def snapshot(*, include_history: bool = False) -> Snapshot:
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
    legacy = _load_legacy(root)
    if legacy != _FORMAT:
        windows = [row["window"] for row in legacy["observations"] if since <= row["window"]["observed_at"] <= now]
        return sorted(windows, key=lambda window: window["observed_at"])

    def query(db: sqlite3.Connection) -> list[StoredWindow]:
        rows = db.execute(
            "SELECT payload FROM history WHERE stamp BETWEEN ? AND ? ORDER BY stamp, seq", (since - HISTORY_SLOT_SECONDS, now)
        )
        windows = [window for row in rows for window in observed_windows(json.loads(row[0]))]
        windows = [window for window in windows if since <= window["observed_at"] <= now]
        return sorted(windows, key=lambda window: window["observed_at"])

    return _query_read_only(root, query)
