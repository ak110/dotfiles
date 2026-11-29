import json
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

from agent_toolkit._common import usage_observation as subject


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


def test_weekly_prediction_is_scoped_and_does_not_materialize_history(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 3000.0)
    window = subject.QuotaWindow(
        "codex", "verified", "codex:secondary", 80, 10000, 1200, contract="pro", duration_seconds=604800
    )
    for stamp, used, active in ((1200, 80, 0), (2100, 89, 90), (3000, 98, 180)):
        subject.observe(
            [
                replace(window, observed_at=stamp, used_percent=used),
                replace(window, observed_at=stamp, account="other", used_percent=(stamp - 1200) / 20),
                replace(window, observed_at=stamp, window_id="other:primary", used_percent=(stamp - 1200) / 20),
            ],
            setting_signature="s",
            active_seconds=active,
        )
    expected = (0.1, 0.1, 10000)
    predict = partial(
        subject.weekly_prediction, account=window.account, contract=window.contract, window_id=window.window_id, setting="s"
    )
    assert predict() == pytest.approx(expected)
    assert predict(now=3600) == pytest.approx(expected)
    assert predict(now=3600.1) is None

    def forbidden():
        pytest.fail("定期確認に履歴の全読出しを使用した")

    monkeypatch.setattr(subject, "_read", forbidden)
    assert predict() == pytest.approx(expected)


def test_weekly_prediction_does_not_reuse_activity_before_account_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 5400.0)
    base = subject.QuotaWindow("codex", "a", "codex:secondary", 10, 10000, 0, contract="pro", duration_seconds=604800)
    observe = partial(subject.observe, setting_signature="s")
    predict = partial(subject.weekly_prediction, account="a", contract="pro", window_id="codex:secondary", setting="s")
    for stamp, account, used, active in ((600, "a", 10, 0), (1500, "a", 11, 450), (2400, "a", 12, 900), (2700, "b", 80, 1050)):
        observe([replace(base, observed_at=stamp, account=account, used_percent=used)], active_seconds=active)

    returned_at = 3600.0
    observe([replace(base, observed_at=returned_at, used_percent=13)], active_seconds=1500)
    assert predict(now=3600) == pytest.approx((1 / 600, 0.5, 10000))
    assert predict(now=3600, since=returned_at) is None

    observe([replace(base, observed_at=4500, used_percent=14)], active_seconds=1950)
    assert predict(now=4500, since=returned_at) == (1 / 450, None, 10000)

    observe([replace(base, observed_at=5399, used_percent=15)], active_seconds=2400)
    assert predict(now=5399, since=returned_at) == (1 / 450, None, 10000)
    observe([replace(base, observed_at=5400, used_percent=16)], active_seconds=2401)
    assert predict(now=5400, since=returned_at) == pytest.approx((1, 901 / 1800, 10000))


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
def test_observe_and_prediction_work_does_not_scan_dense_history(tmp_path, monkeypatch, count):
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
    steps = 0
    database = subject._database  # pylint: disable=protected-access

    def progress():
        nonlocal steps
        steps += 1
        return 0

    @contextmanager
    def measured(*args, **kwargs):
        with database(*args, **kwargs) as db:
            db.set_progress_handler(progress, 1)
            yield db

    monkeypatch.setattr(subject, "_database", measured)
    subject.observe([replace(base, observed_at=20000, used_percent=93)], setting_signature="s", active_seconds=4)
    assert steps < 3000
    steps = 0
    assert subject.weekly_prediction(account="a", contract="pro", window_id="codex:secondary", setting="s") == (1, None, 30000)
    assert steps < 512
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
    crashed = subprocess.run([sys.executable, "-c", code, str(tmp_path), str(marker_written)], check=False, timeout=10)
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


def test_setting_history_survives_switch_without_crossing_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(subject, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(subject.time, "time", lambda: 500.0)
    base = subject.QuotaWindow("codex", "a", "w", 10, 1000, 100, contract="plan")
    for at, used, signature, seconds in [
        (100, 10, "A", 0),
        (200, 20, "A", 10),
        (300, 30, "B", 20),
        (400, 35, "B", 30),
        (500, 40, "A", 40),
    ]:
        subject.observe([replace(base, observed_at=at, used_percent=used)], setting_signature=signature, active_seconds=seconds)
    key = subject.rate_key(base)
    assert subject.snapshot()["setting_rates"] == {"A": {key: 1.0}, "B": {key: 0.5}}
    subject.observe([replace(base, observed_at=600, used_percent=1, resets_at=2000)], setting_signature="A", active_seconds=50)
    assert not subject.snapshot()["setting_rates"]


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


def test_seven_and_thirty_day_boundaries_and_independent_host_roots(tmp_path, monkeypatch):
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
    predict = partial(subject.weekly_prediction, account="a", contract="pro", window_id="codex:secondary", setting="s")
    assert predict() == pytest.approx((0.1, 100 / (7 * 86400), now + 9000))
    assert predict(now=now + 1) == (0.1, None, now + 9000)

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
    assert predict() is None
    monkeypatch.setattr(subject, "state_dir", lambda: local)
    assert predict() is not None
