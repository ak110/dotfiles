import contextlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

from agent_toolkit._common import usage_observation as subject


def _install_step_counter(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    counter = [0]
    database = subject._database  # noqa: SLF001

    @contextmanager
    def measured(*args: Any, **kwargs: Any):
        with database(*args, **kwargs) as db:
            db.set_progress_handler(lambda: counter.__setitem__(0, counter[0] + 1) or 0, 1)
            yield db

    monkeypatch.setattr(subject, "_database", measured)
    return counter


def test_read_codex_quota_uses_only_scoped_latest(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 900.0)
    window = subject.QuotaWindow("codex", "a", "codex:secondary", 50, 2000, 700, contract="pro", duration_seconds=604800)
    read = partial(subject.read_codex_quota, window_ids=("codex:secondary", "codex:primary"), context="here:codex")
    assert read("a", "pro") == ({}, {})
    newer = replace(window, used_percent=24, observed_at=900)
    subject.observe([window])
    short = replace(newer, window_id="codex:primary", used_percent=100)
    subject.observe(
        [newer, replace(newer, account="b", used_percent=99), short],
    )

    def forbidden():
        pytest.fail("点取得で履歴を読んだ")

    monkeypatch.setattr(subject, "_read", forbidden)
    subject.update_codex_metadata("here:codex", lambda _current: {"ordinaryUsageAllowed": True})
    assert read("a", "pro") == ({newer.window_id: newer, short.window_id: short}, {"ordinaryUsageAllowed": True})
    assert read("a", "plus")[0] == {}
    assert read("b", "pro")[0] == {newer.window_id: replace(newer, account="b", used_percent=99)}


def test_duplicate_observation_is_stored_once(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 200.0)
    window = subject.QuotaWindow("codex", "a", "w", 20, 1000, 200)
    subject.observe([window])
    subject.observe([window])
    assert len(subject.snapshot(include_history=True)["history"]) == 1


@pytest.mark.parametrize(
    "count",
    [
        0,
        1000,
        pytest.param(
            10000,
            marks=pytest.mark.cpu_limit(
                2.5,
                reason="実際の保存処理で1万行を用意する準備が大半を占める。通常経路の負荷はSQLite命令数の上限で検査する。",
            ),
        ),
    ],
)
def test_observe_work_does_not_scan_dense_history(tmp_path, monkeypatch, count):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 20000.0)
    monkeypatch.setattr(subject, "HISTORY_LIMIT", 10000)
    base = subject.QuotaWindow("codex", "a", "codex:secondary", 90, 30000, 19997, contract="pro", duration_seconds=604800)
    subject.observe(
        [replace(base, observed_at=19996 - (count - i) / 20, used_percent=i % 2) for i in range(max(0, count - 3))],
    )
    for stamp, used in ((19997, 90), (19998, 91), (19999, 92)):
        subject.observe([replace(base, observed_at=stamp, used_percent=used)])
    counter = _install_step_counter(monkeypatch)
    subject.observe([replace(base, observed_at=20000, used_percent=93)])
    assert counter[0] < 3000
    assert len(subject.snapshot(include_history=True)["history"]) == min(10000, max(count, 3) + 1)


def test_invalid_percent(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    subject.observe([subject.QuotaWindow("codex", "a", "w", float("nan"), None, 100)])
    assert subject.snapshot()["windows"][0]["used_percent"] is None


def test_observations_are_exchanged_with_versions_that_measured_rates(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 300.0)
    window = subject.QuotaWindow("codex", "a", "w", 20, 1000, 200)
    subject.observe([window])
    old_fields = {"setting": "s", "rate": 0.5, "mixed": True, "active_seconds": 1.0, "activity_total": 9.0, "producer": "p"}
    with subject._database(tmp_path) as db:  # noqa: SLF001
        for table in ("history", "latest"):
            ((payload,),) = db.execute(f"SELECT payload FROM {table}").fetchall()
            assert {"window", "setting", "rate"} <= json.loads(payload).keys()
            db.execute(f"UPDATE {table} SET payload=?", (json.dumps({**json.loads(payload), **old_fields}),))
    assert subject.snapshot()["windows"] == [subject.stored_window(window)]
    newer = replace(window, used_percent=30, observed_at=300)
    subject.observe([newer])
    observed = subject.snapshot(include_history=True)
    assert observed["windows"] == [subject.stored_window(newer)]
    assert observed["history"] == [subject.stored_window(window), subject.stored_window(newer)]


def test_thirty_day_boundary_and_independent_host_roots(tmp_path, monkeypatch):
    local, remote = tmp_path / "local", tmp_path / "remote"
    now = 3_000_000.0
    monkeypatch.setattr(subject.time, "time", lambda: now)
    monkeypatch.setattr(subject, "state_dir", lambda: local)
    window = subject.QuotaWindow("codex", "a", "codex:secondary", 80, now + 9000, now, contract="pro", duration_seconds=604800)
    for stamp, used in ((now - 7 * 86400, 80), (now - 7 * 86400 + 400, 83), (now, 88)):
        subject.observe([replace(window, observed_at=stamp, used_percent=used)])

    claude = subject.QuotaWindow("claude", "a", "weekly_all", 20, None, now - 30 * 86400)
    subject.observe(
        [replace(claude, window_id="old", observed_at=claude.observed_at - 1), claude],
    )
    assert [row["window_id"] for row in subject.snapshot(include_history=True)["history"] if row["engine"] == "claude"] == [
        "weekly_all"
    ]
    monkeypatch.setattr(subject, "state_dir", lambda: remote)
    assert subject.snapshot(include_history=True)["history"] == []
    subject.observe([replace(window, account="b")])
    assert {row["account"] for row in subject.snapshot()["windows"] if row["engine"] == "codex"} == {"b"}
    monkeypatch.setattr(subject, "state_dir", lambda: local)
    assert {row["account"] for row in subject.snapshot()["windows"] if row["engine"] == "codex"} == {"a"}


def test_reads_during_first_creation_see_no_database(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    building = tmp_path / "usage-observations.sqlite3.creating"
    building.write_text("前の作成が途中で止まった残り", encoding="utf-8")
    seen: list[object] = []
    replace_file = subject.os.replace

    def reading_before_completion(source, target):
        if target == tmp_path / "usage-observations.sqlite3":
            seen.append(subject.read_credit_shortage("claude"))
            seen.append(subject.snapshot()["windows"])
            with subject.allocation_database(tmp_path, write=False) as reader:
                seen.append(reader)
        replace_file(source, target)

    monkeypatch.setattr(subject.os, "replace", reading_before_completion)
    subject.record_credit_shortage("claude", 100.0)

    assert seen == [None, [], None]
    assert subject.read_credit_shortage("claude") == 100.0
    assert not building.exists()


def test_snapshot_without_history_does_not_scan_dense_history(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    now = 50_000.0
    monkeypatch.setattr(subject.time, "time", lambda: now)
    claude = subject.QuotaWindow("claude", "a", "seven_day", 30, now + 9000, now - 10 * 86400, contract="max")
    subject.observe(
        [replace(claude, observed_at=now - 10 * 86400 + i) for i in range(3000)],
    )
    codex_window = subject.QuotaWindow("codex", "a", "weekly", 40, now + 9000, now - 1800, contract="pro")
    subject.observe([codex_window])
    subject.observe([replace(codex_window, observed_at=now - 900, used_percent=42)])
    subject.observe([replace(codex_window, observed_at=now, used_percent=44)])

    counter = _install_step_counter(monkeypatch)
    snap = subject.snapshot(include_history=False)
    assert "history" not in snap
    assert counter[0] < 3000
    assert {w["engine"] for w in snap["current_windows"]} == {"claude", "codex"}


def test_reading_history_takes_few_rows_from_sqlite(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    now = 50_000_000.0
    monkeypatch.setattr(subject.time, "time", lambda: now)
    window = subject.QuotaWindow("claude", "a", "seven_day", 0, now + 9000, now, contract="max")
    subject.observe([replace(window, observed_at=now - 500 + i, used_percent=i / 8) for i in range(300)])
    fetched = []
    database = subject._database  # noqa: SLF001

    @contextmanager
    def counting(*args: Any, **kwargs: Any):
        with database(*args, **kwargs) as db:
            db.row_factory = lambda _cursor, row: fetched.append(row) or row
            yield db

    monkeypatch.setattr(subject, "_database", counting)
    history = subject.snapshot(include_history=True)["history"]
    assert [row["used_percent"] for row in history] == [i / 8 for i in range(300)]
    assert [row["used_percent"] for row in subject.pacing_history(now)] == [i / 8 for i in range(300)]
    assert len(fetched) < 20, "1行ずつ取り出すと、計算の多いスレッドと並んだ時に行の数だけGILを待つ"


@contextmanager
def _open_reader(path, seconds):
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.execute("BEGIN")
    connection.execute("SELECT count(*) FROM values_store").fetchone()
    timer = threading.Timer(seconds, connection.rollback)
    timer.start()
    try:
        yield
    finally:
        timer.join()
        connection.close()


def test_writes_finish_after_a_long_reader(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    subject.record_credit_shortage("claude", 100.0)
    _leave_unconverted(tmp_path / "usage-observations.sqlite3")
    with _open_reader(tmp_path / "usage-observations.sqlite3", 1.0), subject.allocation_database(tmp_path, write=True) as db:
        assert db is not None
        db.execute("CREATE TABLE kept(value)")
    with subject.allocation_database(tmp_path, write=False) as db:
        assert db is not None
        assert db.execute("SELECT count(*) FROM kept").fetchone()[0] == 0


def test_readers_and_writers_do_not_wait_for_each_other(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject, "READ_LOCK_WAIT_SECONDS", 0.0)
    subject.record_credit_shortage("claude", 100.0)
    with subject.allocation_database(tmp_path, write=False) as reader:
        assert reader is not None
        with subject.allocation_database(tmp_path, write=True) as db:
            assert db is not None
            db.execute("CREATE TABLE kept(value)")
            assert subject.read_credit_shortage("claude") == 100.0
        subject.record_credit_shortage("claude", 200.0)
        assert subject.read_credit_shortage("claude") == 200.0
        assert reader.execute("SELECT 1 FROM sqlite_schema WHERE name='kept'").fetchone() is None


def _leave_unconverted(path):
    with contextlib.closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"


def _journal_mode(path):
    with contextlib.closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA journal_mode").fetchone()[0]


def test_existing_database_is_converted_when_no_reader_is_open(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    path = tmp_path / "usage-observations.sqlite3"
    subject.record_credit_shortage("claude", 100.0)
    _leave_unconverted(path)
    with _open_reader(path, 1.0):
        subject.record_credit_shortage("claude", 200.0)
    assert _journal_mode(path) == "delete"
    assert subject.read_credit_shortage("claude") == 200.0
    subject.record_credit_shortage("claude", 300.0)
    assert _journal_mode(path) == "wal"
    assert subject.read_credit_shortage("claude") == 300.0


@pytest.mark.parametrize("explicit_commit", [False, True])
def test_best_effort_write_is_dropped_while_a_reader_is_open(tmp_path, monkeypatch, explicit_commit):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    subject.record_credit_shortage("claude", 100.0)
    path = tmp_path / "usage-observations.sqlite3"
    _leave_unconverted(path)
    with _open_reader(path, 0.3), subject.allocation_database(tmp_path, write=True, best_effort=True) as db:
        assert db is not None
        db.execute("CREATE TABLE dropped(value)")
        if explicit_commit:
            db.commit()
    with subject.allocation_database(tmp_path, write=False) as db:
        assert db is not None
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='dropped'").fetchone() is None


@contextmanager
def _locked_until_retry(path, monkeypatch):
    locked, retried = threading.Event(), threading.Event()

    def hold() -> None:
        with contextlib.closing(sqlite3.connect(path, timeout=0.0, isolation_level=None)) as db:
            try:
                db.execute("BEGIN EXCLUSIVE")
            finally:
                locked.set()
            retried.wait()
            db.execute("COMMIT")

    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as patch:
        worker = pool.submit(hold)
        locked.wait()

        def release_on_retry(_seconds: float) -> None:
            retried.set()
            worker.result()

        patch.setattr(subject.time, "sleep", release_on_retry)
        try:
            yield
            assert retried.is_set(), "ロック競合の再試行を通らなかった"
        finally:
            retried.set()


def test_read_waits_for_transient_lock_and_propagates_non_lock_errors_fast(tmp_path, monkeypatch):
    from agent_toolkit._common import payg_spending

    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    now = 10_000.0
    monkeypatch.setattr(subject.time, "time", lambda: now)
    window = subject.QuotaWindow("claude", "acct", "seven_day", 25.0, now + 3600, now, contract="max")
    subject.observe([window])
    spending = payg_spending.Spending(tmp_path, "host1")
    spending.withdraw(spending.claim("claude", ("host1",), 1, 0))

    db_path = tmp_path / "usage-observations.sqlite3"
    monkeypatch.setattr(subject, "_READ_ATTEMPT_TIMEOUT_SECONDS", 0.0)
    # WALでは読み取りがロックと競合しない。 pyfltr: allow-comment(外部制約)
    _leave_unconverted(db_path)
    with _locked_until_retry(db_path, monkeypatch):
        assert subject.snapshot()["current_windows"][0]["used_percent"] == 25.0
    with _locked_until_retry(db_path, monkeypatch):
        assert subject.latest_windows("claude", "acct")[0]["used_percent"] == 25.0
    with _locked_until_retry(db_path, monkeypatch):
        assert spending.claim("claude", ("host1",), 1, 0)

    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE latest")
    conn.commit()
    conn.close()
    pauses: list[float] = []
    monkeypatch.setattr(subject.time, "sleep", pauses.append)
    with pytest.raises(ValueError, match="no such table: latest"):
        subject.snapshot()
    assert not pauses
