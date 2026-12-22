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
    subject.observe([window], setting_signature="s", active_seconds=0)
    short = replace(newer, window_id="codex:primary", used_percent=100)
    subject.observe(
        [newer, replace(newer, account="b", used_percent=99), short],
        setting_signature="s",
        active_seconds=10,
    )

    def forbidden():
        pytest.fail("点取得で履歴を読んだ")

    monkeypatch.setattr(subject, "_read", forbidden)
    subject.update_codex_metadata("here:codex", lambda _current: {"ordinaryUsageAllowed": True})
    assert read("a", "pro") == ({newer.window_id: newer, short.window_id: short}, {"ordinaryUsageAllowed": True})
    assert read("a", "plus")[0] == {}
    assert read("b", "pro")[0] == {newer.window_id: replace(newer, account="b", used_percent=99)}


def test_rate_and_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 200.0)
    subject.observe([subject.QuotaWindow("codex", "a", "w", 10, 1000, 100)], setting_signature="s", active_seconds=0)
    window = subject.QuotaWindow("codex", "a", "w", 20, 1000, 200)
    subject.observe([window], setting_signature="s", active_seconds=10)
    subject.observe([window], setting_signature="s", active_seconds=1)
    assert subject.snapshot()["rates"] == {subject.rate_key(window): 1}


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
    base = subject.QuotaWindow("codex", "a", "codex:secondary", 90, 30000, 19997, contract="pro", duration_seconds=604800)
    subject.observe(
        [replace(base, observed_at=19996 - (count - i) / 20) for i in range(max(0, count - 3))],
        setting_signature="s",
        active_seconds=0,
    )
    for stamp, used, active in ((19997, 90, 1), (19998, 91, 2), (19999, 92, 3)):
        subject.observe([replace(base, observed_at=stamp, used_percent=used)], setting_signature="s", active_seconds=active)
    counter = _install_step_counter(monkeypatch)
    subject.observe([replace(base, observed_at=20000, used_percent=93)], setting_signature="s", active_seconds=4)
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
store.observe([], setting_signature="s", active_seconds=0)
"""
    crashed = subprocess.run([sys.executable, "-c", code, str(tmp_path), str(marker_written)], check=False)
    assert crashed.returncode == 42
    assert (json.loads(path.read_text("utf-8")) != source) is marker_written
    assert subject.snapshot(include_history=True)["history"] == [payload["window"]]
    monkeypatch.setattr(subject.time, "time", lambda: 300.0)
    subject.observe(
        [subject.QuotaWindow("codex", "new", "codex:secondary", 50, 6000, 300)], setting_signature="s", active_seconds=0
    )
    assert [row["engine"] for row in subject.snapshot(include_history=True)["history"]] == ["claude", "codex"]
    assert subject.read_codex_metadata("context:codex") == {"reset_available_count": 1}
    (tmp_path / "usage-settings.json").write_text(
        json.dumps({"metadata": {"context:codex": {"reset_available_count": None}}}), encoding="utf-8"
    )
    assert subject.read_codex_metadata("context:codex") == {"reset_available_count": 1}


def test_invalid_percent(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    subject.observe([subject.QuotaWindow("codex", "a", "w", float("nan"), None, 100)], setting_signature="s", active_seconds=10)
    assert subject.snapshot()["windows"][0]["used_percent"] is None


@pytest.mark.parametrize("change", ["account", "contract", "setting", "reset", "recovery"])
def test_pace_does_not_cross_observation_boundary(tmp_path, monkeypatch, change):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 300.0)
    first = subject.QuotaWindow("codex", "a", "w", 10, 1000, 100)
    second = replace(first, used_percent=20, observed_at=200)
    subject.observe([first], setting_signature="model-a", active_seconds=0)
    subject.observe([second], setting_signature="model-a", active_seconds=10)
    assert subject.snapshot()["rates"]
    changes: dict[str, dict[str, Any]] = {
        "account": {"account": "b"},
        "contract": {"contract": "new"},
        "reset": {"resets_at": 2000},
        "recovery": {"used_percent": 5},
        "setting": {},
    }
    next_window = replace(second, observed_at=300, **changes[change])
    subject.observe([next_window], setting_signature="model-b" if change == "setting" else "model-a", active_seconds=20)
    assert subject.rate_key(next_window) not in subject.snapshot()["rates"]


def test_activity_counters_from_other_producer_are_not_subtracted(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 400.0)
    base = subject.QuotaWindow("codex", "a", "w", 10, 1000, 100)
    subject.observe([base], setting_signature="s", active_seconds=0)
    subject.observe([replace(base, used_percent=20, observed_at=200)], setting_signature="s", active_seconds=10)
    monkeypatch.setattr(subject, "_PRODUCER", "different-process")
    subject.observe([replace(base, used_percent=30, observed_at=300)], setting_signature="s", active_seconds=1000)
    assert not subject.snapshot()["rates"]
    subject.observe([replace(base, used_percent=40, observed_at=400)], setting_signature="s", active_seconds=1010)
    assert list(subject.snapshot()["rates"].values()) == [1.0]


def test_activity_ratio_requires_recent_codex_history_from_one_producer(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 3000.0)
    window = subject.QuotaWindow("codex", "a", "weekly", 10, 10000, 1200, contract="plan")
    subject.observe([window], setting_signature="s", active_seconds=0)
    subject.observe([replace(window, observed_at=2100)], setting_signature="s", active_seconds=90)
    assert subject.snapshot(now=2100)["activity_ratio"] is None
    subject.observe([replace(window, observed_at=3000)], setting_signature="s", active_seconds=180)
    assert subject.snapshot()["activity_ratio"] == pytest.approx(0.1)
    assert subject.snapshot(now=3601)["activity_ratio"] is None
    monkeypatch.setattr(subject, "_PRODUCER", "new")
    subject.observe([replace(window, observed_at=3001)], setting_signature="s", active_seconds=10)
    assert subject.snapshot(now=3001)["activity_ratio"] is None


def test_thirty_day_boundary_and_independent_host_roots(tmp_path, monkeypatch):
    local, remote = tmp_path / "local", tmp_path / "remote"
    now = 3_000_000.0
    monkeypatch.setattr(subject.time, "time", lambda: now)
    monkeypatch.setattr(subject, "state_dir", lambda: local)
    window = subject.QuotaWindow("codex", "a", "codex:secondary", 80, now + 9000, now, contract="pro", duration_seconds=604800)
    for stamp, used, active in (
        (now - 7 * 86400, 80, 0),
        (now - 7 * 86400 + 400, 83, 50),
        (now, 88, 100),
    ):
        subject.observe([replace(window, observed_at=stamp, used_percent=used)], setting_signature="s", active_seconds=active)

    claude = subject.QuotaWindow("claude", "a", "weekly_all", 20, None, now - 30 * 86400)
    subject.observe(
        [replace(claude, window_id="old", observed_at=claude.observed_at - 1), claude],
        setting_signature="s",
        active_seconds=100,
    )
    assert [row["window_id"] for row in subject.snapshot(include_history=True)["history"] if row["engine"] == "claude"] == [
        "weekly_all"
    ]
    monkeypatch.setattr(subject, "state_dir", lambda: remote)
    assert subject.snapshot(include_history=True)["history"] == []
    subject.observe([replace(window, account="b")], setting_signature="s", active_seconds=0)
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
    """履歴一覧を要求しない`snapshot()`は全履歴を走査せず、最新の窓と直近の活動率を保つ。  pyfltr: allow-comment"""
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    now = 50_000.0
    monkeypatch.setattr(subject.time, "time", lambda: now)
    claude = subject.QuotaWindow("claude", "a", "seven_day", 30, now + 9000, now - 10 * 86400, contract="max")
    subject.observe(
        [replace(claude, observed_at=now - 10 * 86400 + i) for i in range(3000)],
        setting_signature="s",
        active_seconds=0,
    )
    codex_window = subject.QuotaWindow("codex", "a", "weekly", 40, now + 9000, now - 1800, contract="pro")
    subject.observe([codex_window], setting_signature="s", active_seconds=0)
    subject.observe([replace(codex_window, observed_at=now - 900, used_percent=42)], setting_signature="s", active_seconds=90)
    subject.observe([replace(codex_window, observed_at=now, used_percent=44)], setting_signature="s", active_seconds=180)

    counter = _install_step_counter(monkeypatch)
    snap = subject.snapshot(now=now, include_history=False)
    assert "history" not in snap
    assert counter[0] < 3000
    assert snap["activity_ratio"] == pytest.approx(0.1)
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
    """読み取りが長く続いても、書き込みは終わりを待って保存する。  pyfltr: allow-comment

    2026-12-22、起動の前の保存がcommitの0.5秒の待ちで「database is locked」になり、担当の同時起動が失敗した。
    """
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    subject.record_credit_shortage("claude", 100.0)
    with _open_reader(tmp_path / "usage-observations.sqlite3", 1.0), subject.allocation_database(tmp_path, write=True) as db:
        assert db is not None
        db.execute("CREATE TABLE kept(value)")
    with subject.allocation_database(tmp_path, write=False) as db:
        assert db is not None
        assert db.execute("SELECT count(*) FROM kept").fetchone()[0] == 0


@pytest.mark.parametrize("explicit_commit", [False, True])
def test_best_effort_write_is_dropped_while_a_reader_is_open(tmp_path, monkeypatch, explicit_commit):
    """できれば保存する記録は、読み取り中でcommitできなくても呼出元を失敗させず、書き残しも作らない。  pyfltr: allow-comment"""
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    subject.record_credit_shortage("claude", 100.0)
    path = tmp_path / "usage-observations.sqlite3"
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
    subject.observe([window], setting_signature="s", active_seconds=0)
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
        assert subject.snapshot(now=now)["current_windows"][0]["used_percent"] == 25.0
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
        subject.snapshot(now=now)
    assert time.monotonic() - started < 2.0
