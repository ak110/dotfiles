import contextlib
import json
import sqlite3
import subprocess
import sys
import threading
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


@pytest.mark.parametrize("marker_written", [False, True])
def test_migration_recovered_in_other_process(tmp_path, monkeypatch, marker_written):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    path = tmp_path / "usage-observations.json"
    payload = {
        "window": {
            "engine": "claude",
            "account": "old",
            "window_id": "weekly",
            "used_percent": 10,
            "resets_at": 6000,
            "observed_at": 100,
            "scope": "all",
            "contract": "plan",
        },
        "identity": ["claude", "old", "weekly", "all", 100],
        "setting": "s",
        "rate": None,
        "mixed": False,
    }
    source = {"observations": [payload], "latest": {"old": payload}, "mixed": False}
    path.write_text(json.dumps(source), encoding="utf-8")
    (tmp_path / "usage-settings.json").write_text(
        json.dumps({"metadata": {"context:codex": {"reset_available_count": 1}}}), encoding="utf-8"
    )
    code = """
import os, sys
from pathlib import Path
from agent_toolkit._common import usage_observation as store
store.state_dir = lambda: Path(sys.argv[1])
write = store.atomic_write
def interrupted(*args, **kwargs):
    if sys.argv[2] == "True":
        write(*args, **kwargs)
    os._exit(42)
store.atomic_write = interrupted
store.observe([])
"""
    crashed = subprocess.run([sys.executable, "-c", code, str(tmp_path), str(marker_written)], check=False)
    assert crashed.returncode == 42
    assert (json.loads(path.read_text("utf-8")) != source) is marker_written
    assert subject.snapshot(include_history=True)["history"] == [{**payload["window"], "rejected": False}]
    monkeypatch.setattr(subject.time, "time", lambda: 300.0)
    subject.observe([subject.QuotaWindow("codex", "new", "codex:secondary", 50, 6000, 300)])
    assert [row["engine"] for row in subject.snapshot(include_history=True)["history"]] == ["claude", "codex"]
    assert subject.read_codex_metadata("context:codex") == {"reset_available_count": 1}
    (tmp_path / "usage-settings.json").write_text(
        json.dumps({"metadata": {"context:codex": {"reset_available_count": None}}}), encoding="utf-8"
    )
    assert subject.read_codex_metadata("context:codex") == {"reset_available_count": 1}


def test_invalid_percent(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    subject.observe([subject.QuotaWindow("codex", "a", "w", float("nan"), None, 100)])
    assert subject.snapshot()["windows"][0]["used_percent"] is None


def test_observations_are_exchanged_with_versions_that_measured_rates(tmp_path, monkeypatch):
    """旧版の常駐プロセスは更新の後も同じDBを使うため、旧版の行を読め、旧版が必須とする欄を残す。  pyfltr: allow-comment"""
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
    """作成の途中のDBを読み取っても`no such table`にならず、観測なしを返す。  pyfltr: allow-comment

    2026-12-17の範囲試験で、作成中のDBを読み取り側が開き「no such table: latest」で担当がfailedになった。
    """
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    seen: list[object] = []
    set_value = subject._set_value  # noqa: SLF001

    def reading_during_creation(db, name, value):
        set_value(db, name, value)
        if not seen:
            seen.append(subject.read_credit_shortage("claude"))
            with subject.allocation_database(tmp_path, write=False) as reader:
                seen.append(reader)
            seen.append(sorted(path.name for path in tmp_path.glob("*.sqlite3")))

    monkeypatch.setattr(subject, "_set_value", reading_during_creation)
    subject.record_credit_shortage("claude", 100.0)

    assert seen == [None, None, []]
    assert subject.read_credit_shortage("claude") == 100.0
    assert not (tmp_path / "usage-observations.sqlite3.migrating").exists()


def test_snapshot_without_history_does_not_scan_dense_history(tmp_path, monkeypatch):
    """履歴一覧を要求しない`snapshot()`は全履歴を走査せず、最新の窓を保つ。  pyfltr: allow-comment"""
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


@contextmanager
def _open_reader(path, seconds):
    """別接続の読み取りを`seconds`秒だけ開いたままにする。  pyfltr: allow-comment"""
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
    """切り替え前のDBでは、読み取りが長く続いても、書き込みは終わりを待って保存する。  pyfltr: allow-comment

    2026-12-22、起動の前の保存がcommitの0.5秒の待ちで「database is locked」になり、担当の同時起動が失敗した。
    """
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
    """読み取りを続けたまま書き込みが確定し、その間に始めた読み取りも待たない。  pyfltr: allow-comment

    2026-12-24、書き込みの確定と読み取りが待ち合い、担当の仕事が「database is locked」で失敗した。
    """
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
    """旧版が作ったDBと同じ記録の形へ戻す。  pyfltr: allow-comment"""
    with contextlib.closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"


def _journal_mode(path):
    with contextlib.closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA journal_mode").fetchone()[0]


def test_existing_database_is_converted_when_no_reader_is_open(tmp_path, monkeypatch):
    """既にあるDBは、読み手がいれば元の形のまま書き、いない時の書き込みで切り替える。  pyfltr: allow-comment"""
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
    """できれば保存する記録は、切り替え前のDBでcommitできなくても呼出元を失敗させず、何も残さない。  pyfltr: allow-comment"""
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


def test_read_waits_for_transient_lock_and_propagates_non_lock_errors_fast(tmp_path, monkeypatch):
    """別接続の排他ロック中は解除を待って読み取り、ロック以外のDB異常は待機せず即座に伝える。  pyfltr: allow-comment"""
    import time
    from contextlib import closing

    from agent_toolkit._common import payg_wallet

    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    now = 10_000.0
    monkeypatch.setattr(subject.time, "time", lambda: now)
    window = subject.QuotaWindow("claude", "acct", "seven_day", 25.0, now + 3600, now, contract="max")
    subject.observe([window])
    ledger = payg_wallet.Ledger(tmp_path, "host1")
    topo = payg_wallet.Topology(
        wallet=payg_wallet.Wallet(environment="host1", engine="claude", account="acct"),
        generation=1,
        members=("host1",),
    )
    assert ledger.register(topo, approved=True)

    db_path = tmp_path / "usage-observations.sqlite3"
    locked = threading.Event()

    def lock_briefly() -> None:
        with closing(sqlite3.connect(db_path, timeout=0.0, isolation_level=None)) as lock_db:
            lock_db.execute("BEGIN EXCLUSIVE")
            locked.set()
            time.sleep(0.25)
            lock_db.execute("COMMIT")

    worker = threading.Thread(target=lock_briefly)
    worker.start()
    locked.wait()
    try:
        assert subject.snapshot()["current_windows"][0]["used_percent"] == 25.0
        assert subject.latest_windows("claude", "acct")[0]["used_percent"] == 25.0
        assert ledger.register(topo, approved=True)
    finally:
        worker.join()

    # 競合以外のエラー（表欠落など）は再試行で待たずにそのまま伝える。  pyfltr: allow-comment
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE latest")
    conn.commit()
    conn.close()
    started = time.monotonic()
    with pytest.raises(ValueError, match="no such table: latest"):
        subject.snapshot()
    assert time.monotonic() - started < 2.0
