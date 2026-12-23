"""利用枠の履歴が、見積もりに要る期間だけ残ることの試験。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import random
from dataclasses import replace

import pytest

from agent_toolkit._common import usage_demand, usage_observation, usage_pacing

_DAY = 86400
_NOW = 2_000_000_000 // 1800 * 1800 + 1000.0
_RESET = float((int(_NOW) // 60) * 60 + 3 * 3600)


@pytest.fixture(name="clock", autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch, tmp_path) -> list[float]:
    clock = [_NOW]
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_observation.time, "time", lambda: clock[0])
    return clock


def _weekly(stamp: float, used: float | None, reset: float = _RESET) -> usage_observation.QuotaWindow:
    return usage_observation.QuotaWindow(
        "claude", "a", "weekly_all", used, reset, stamp, contract="max", duration_seconds=7 * _DAY
    )


def _short(stamp: float, used: float | None, *, rejected: bool = False) -> usage_observation.QuotaWindow:
    reset = (int(stamp) // 18000 + 1) * 18000.0
    return usage_observation.QuotaWindow(
        "claude", "a", "session", used, reset, stamp, contract="max", duration_seconds=18000, rejected=rejected
    )


def _stored() -> list[usage_observation.StoredWindow]:
    return usage_observation.snapshot(include_history=True)["history"]


def test_notifications_of_unchanged_values_do_not_push_out_four_weeks(clock: list[float], tmp_path) -> None:
    """同時に動く担当の通知が1日5000行の速さで届いても、4週前の同じ時間帯の消費を見積もれる。  pyfltr: allow-comment

    2026-12-24のcirceでは、値が変わらない通知が履歴の1万行を2日で使い切った。
    """
    past = _NOW - 7 * _DAY
    old_reset = _RESET - 7 * _DAY
    slot = int(past) // 1800
    usage_observation.observe([_weekly(past + step * 60, 10 + step, old_reset) for step in range(10)])
    rows = [_short(_NOW - 2 * _DAY + step * (2 * _DAY / 10000), None) for step in range(10000)]
    usage_observation.observe(rows)
    usage_observation.observe([_weekly(_NOW - 60, 50), _weekly(_NOW, 50)])

    history = usage_observation.claude_weekly_history("a", observed_since=_NOW - 28 * _DAY)
    report = usage_demand.estimate([slot], history, clock[0])

    assert report["manual_window_percent"] == 9
    with usage_observation.allocation_database(tmp_path, write=False) as db:
        assert db is not None and db.execute("SELECT count(*) FROM history").fetchone()[0] < 200


def test_steady_use_is_measured_in_every_half_hour() -> None:
    """使用率が長く変わらない間も、30分ごとの区間が「測った結果0%」として残る。  pyfltr: allow-comment"""
    past = _NOW - 7 * _DAY
    old_reset = _RESET - 7 * _DAY
    slot = int(past) // 1800
    usage_observation.observe([_weekly(past + step * 290, 20, old_reset) for step in range(30)])
    usage_observation.observe([_weekly(past + 30 * 290, 23, old_reset), _weekly(_NOW, 50)])

    history = usage_observation.claude_weekly_history("a", observed_since=_NOW - 28 * _DAY)
    report = usage_demand.estimate(list(range(slot, slot + 6)), history, _NOW)

    assert report["manual_window_percent"] == 3


def test_latest_unchanged_observation_ends_the_history() -> None:
    """履歴へ足さなかった最新の観測も、見積もりの最新値として新しい時刻で読める。  pyfltr: allow-comment"""
    usage_observation.observe([_weekly(_NOW - 600, 50), _weekly(_NOW - 300, 50), _weekly(_NOW, 50)])

    history = usage_observation.claude_weekly_history("a", observed_since=_NOW - 28 * _DAY)
    assert [row["observed_at"] for row in history] == [_NOW, _NOW - 600]
    assert usage_demand.estimate([], history, _NOW)["other_window_percent"] == 0
    assert [row["observed_at"] for row in usage_observation.pacing_history(_NOW)] == [_NOW - 600, _NOW]
    assert [row["observed_at"] for row in _stored()] == [_NOW - 600, _NOW]
    assert usage_observation.snapshot()["windows"][0]["observed_at"] == _NOW


@pytest.mark.parametrize(
    "change",
    [
        {"used_percent": 51.0},
        {"used_percent": None},
        {"rejected": True},
        {"contract": "team"},
        {"resets_at": _RESET + 7 * _DAY},
    ],
)
def test_every_change_is_kept(change: dict) -> None:
    window = _weekly(_NOW - 20, 50)
    changed = replace(window, observed_at=_NOW - 10, **change)
    usage_observation.observe([window, changed, replace(window, observed_at=_NOW)])
    assert [row["observed_at"] for row in _stored()] == [_NOW - 20, _NOW - 10, _NOW]


def test_jitter_of_the_reset_time_is_not_a_change() -> None:
    """Codexの解除予定は観測ごとに数秒揺れる。  pyfltr: allow-comment"""
    window = usage_observation.QuotaWindow("codex", "a", "codex:primary", 5, _RESET, _NOW - 90, contract="pro")
    usage_observation.observe(
        [replace(window, observed_at=_NOW - 90 + step, resets_at=_RESET + step % 3) for step in range(90)]
    )
    assert len(_stored()) == 2


def test_capacity_counts_the_increase_from_the_start_of_the_short_window() -> None:
    """短い枠の開始の前後で値が同じでも、枠の中の増え方を開始の値から数える。  pyfltr: allow-comment"""
    start = (int(_NOW) // 18000 - 2) * 18000.0 + 600
    reset = start + 18000
    weekly = [(start - 9000, 7), (start - 200, 10), (start + 100, 10), (start + 300, 11), (start + 9000, 14), (reset - 100, 16)]
    usage_observation.observe([_weekly(stamp, used) for stamp, used in weekly])
    usage_observation.observe([replace(_short(reset - 60, 100), resets_at=reset)])

    ((_, pace),) = usage_pacing.by_account(_NOW).items()
    assert pace["S"] == 6


def test_history_limit_removes_the_oldest_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_observation, "HISTORY_LIMIT", 50)
    usage_observation.observe([_weekly(_NOW - 100 + step, step) for step in range(60)])
    assert [row["used_percent"] for row in _stored()] == list(range(10, 60))
    assert json.dumps(_stored())


def _read_and_raw(rows: list[usage_observation.QuotaWindow]) -> tuple[list[usage_observation.StoredWindow], list]:
    """保存して読み戻した履歴と、まとめずに全ての観測を並べた履歴を返す。  pyfltr: allow-comment"""
    usage_observation.observe(rows)
    raw = [usage_observation.stored_window(row) for row in reversed(rows)]
    return usage_observation.claude_weekly_history("a", observed_since=_NOW - 28 * _DAY), raw


@pytest.mark.parametrize("phase", [0, 700])
@pytest.mark.parametrize("interval", [305, 420, 900, 1200, 1800])
def test_sparse_observations_are_measured_like_the_full_history(interval: int, phase: int) -> None:
    """観測が5分より空くホストでも、手動の8時間の全ての30分が測れ、消費の合計が真の値と合う。  pyfltr: allow-comment"""
    start = (int(_NOW) // 1800 - 336) * 1800.0
    stamps = [start + phase + step * interval for step in range((8 * 3600 - phase) // interval + 1)]
    rows = [_weekly(stamp, 20 + (stamp - start) // 6000, _RESET - 7 * _DAY) for stamp in stamps]
    history, raw = _read_and_raw([*rows, _weekly(_NOW, 50, _RESET + 6 * 3600)])
    slots = sorted({int(stamp) // 1800 for stamp in stamps[:-1]})

    report = usage_demand.estimate(slots, history, _NOW)

    assert report["matching_half_hours"] == len(slots) >= 15
    assert report["manual_window_percent"] == (stamps[-1] - start) // 6000
    assert report == usage_demand.estimate(slots, raw, _NOW)


def test_interrupted_observation_stays_unmeasured() -> None:
    """30分を超えて観測が途切れた区間は、途切れの前後の値が同じでも測ったことにしない。  pyfltr: allow-comment"""
    slot = int(_NOW) // 1800 - 336
    reset = _RESET - 7 * _DAY
    rows = [_weekly(slot * 1800 + offset, used, reset) for offset, used in ((1790, 20), (3700, 20), (3900, 24), (5300, 24))]
    history, _raw = _read_and_raw([*rows, _weekly(_NOW, 50)])

    assert usage_demand.estimate([slot], history, _NOW)["manual_window_percent"] is None
    assert usage_demand.estimate([slot + 1], history, _NOW)["manual_window_percent"] is None
    assert usage_demand.estimate([slot + 2], history, _NOW)["manual_window_percent"] == 4


@pytest.mark.parametrize("seed", range(12))
def test_merged_history_gives_the_same_estimate_as_every_observation(seed: int) -> None:
    """間隔・途切れ・使用率のない通知・解除予定の補正が混ざっても、まとめる前と同じ見積もりになる。  pyfltr: allow-comment"""
    chance = random.Random(seed)
    stamp, used, reset = _NOW - 23 * 3600, 5, _RESET
    rows = []
    while stamp < _NOW - 60:
        used += chance.random() < 0.1
        if chance.random() < 0.02:
            reset += 60
        if chance.random() < 0.3:
            rows.append(replace(_weekly(stamp, None, reset), window_id="seven_day"))
        else:
            rows.append(_weekly(stamp, used, reset))
        stamp += chance.choice([60, 290, 420, 900, 1500, 1900])
    history, raw = _read_and_raw([*rows, _weekly(_NOW, used, reset)])
    assert len(history) < len(raw)

    for manual in ([], [slot for slot in range(int(_NOW) // 1800 - 48, int(_NOW) // 1800) if chance.random() < 0.5]):
        assert usage_demand.estimate(manual, history, _NOW) == usage_demand.estimate(manual, raw, _NOW)


def test_last_value_before_a_notification_keeps_its_observed_time() -> None:
    """使用率のない通知が続いても、直前の値を最後に観測した時刻が残る。  pyfltr: allow-comment"""
    usage_observation.observe([_weekly(_NOW - 900, 50), _weekly(_NOW - 300, 50), _weekly(_NOW, None)])
    observed = usage_observation.snapshot(include_history=True)
    latest: dict = {**observed["windows"][0]}
    assert usage_observation.carry_claude_usage(latest, observed["history"])["usage_observed_at"] == _NOW - 300


def test_rows_of_the_previous_version_are_read_and_continued(tmp_path) -> None:
    """旧版は観測ごとに1行を足し、まとめた最後の時刻を書かない。続けて書いても時刻を失わない。  pyfltr: allow-comment"""
    usage_observation.observe([_weekly(_NOW - 900, 50)])
    with usage_observation.allocation_database(tmp_path, write=True) as db:
        assert db is not None
        window = usage_observation.stored_window(_weekly(_NOW - 600, 50))
        key = json.dumps(["claude", "a", "weekly_all", "all"])
        payload = json.dumps({"identity": [], "window": window, "setting": "", "rate": None})
        db.execute("INSERT INTO history VALUES (2, ?, ?, ?, 2, 0, NULL, ?)", (key, key, _NOW - 600, payload))
        db.execute("UPDATE latest SET seq=2, stamp=?, payload=?", (_NOW - 600, payload))
        db.execute("UPDATE values_store SET value='2'")
    usage_observation.observe([_weekly(_NOW - 300, 50), _weekly(_NOW, 51)])
    assert [row["observed_at"] - _NOW for row in _stored()] == [-900, -600, -300, 0]
