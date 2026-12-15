"""Claude週次枠の保護が直近の消費速度で止めるかの試験。  pyfltr: allow-comment"""

import pytest

from agent_toolkit._agents_server import backends, manager_start
from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly
from agent_toolkit._common import claude_quota_guard

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")

_HOUR = 3600
_WEEK = 7 * 24 * _HOUR
_START = 2_000_000_000
_RESET = _START + _WEEK


def _observe(monkeypatch: pytest.MonkeyPatch, hours: float, percent: float) -> int:
    now = int(_START + hours * _HOUR)
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=_RESET - now, now=now)
    return now


def _decision(now: int) -> claude_quota_guard.GuardDecision:
    window, prediction = claude_quota_guard.observed(now=now)
    threshold = claude_quota_guard.effective_threshold(90.0, window, now=now)
    return claude_quota_guard.evaluate(prediction, threshold=threshold, window=window, now=now)


def test_stopped_consumption_after_heavy_start_allows_new_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    # 2026-12-15の観測に近い形: 週の前半に33%まで使い、直近4.6時間はほぼ消費していない。  pyfltr: allow-comment
    _observe(monkeypatch, 15.0, 32.5)
    now = _observe(monkeypatch, 19.6, 33.0)
    decision = _decision(now)
    assert not decision.blocked
    manager_start.check_claude_quota("execute")


def test_recent_consumption_that_exhausts_the_week_still_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    # 直近4.6時間で13%増えた速度では、余裕幅が0になる時刻より前に上限へ達する。  pyfltr: allow-comment
    _observe(monkeypatch, 15.0, 20.0)
    now = _observe(monkeypatch, 19.6, 33.0)
    decision = _decision(now)
    assert decision.blocked
    assert decision.reason == "pace"
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start.check_claude_quota("execute")
    # 消費が止まれば、遅くとも直近の区間が過ぎた時点で解ける（二分探索の精度は1秒）。  pyfltr: allow-comment
    window, _prediction = claude_quota_guard.observed(now=now)
    assert window is not None
    released = claude_quota_guard.released_at(window, threshold=90.0, now=now)
    assert released is not None
    assert now < released <= now + claude_quota_guard.RECENT_SECONDS + 1


def test_without_recent_baseline_the_weekly_average_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    # 3時間以上前の観測がなければ、従来どおり週の開始からの平均で止める。  pyfltr: allow-comment
    _observe(monkeypatch, 18.0, 32.5)
    now = _observe(monkeypatch, 19.6, 33.0)
    decision = _decision(now)
    assert decision.blocked
    assert decision.reason == "pace"


def test_launches_pass_until_a_fast_observation_arrives(monkeypatch: pytest.MonkeyPatch) -> None:
    # 保護は並行数を数えない。観測が更新されない間の起動は続けて受け付ける。  pyfltr: allow-comment
    # 並行数の上限は期間配分と同時数の上限が持つ。  pyfltr: allow-comment
    _observe(monkeypatch, 15.0, 32.5)
    now = _observe(monkeypatch, 19.6, 33.0)
    for _ in range(3):
        manager_start.check_claude_quota("execute")
    # 起動した担当の消費で直近の速度が使い切る水準に達した観測が届くと、次の新規起動から止める。  pyfltr: allow-comment
    later = _observe(monkeypatch, 19.6 + 0.5, 40.0)
    assert later > now
    assert _decision(later).reason == "pace"
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start.check_claude_quota("execute")


@pytest.mark.parametrize(
    ("observations", "blocked", "forecast"),
    [
        # 週平均では到達する見込みだが、直近の消費は止まっている。  pyfltr: allow-comment
        (((15.0, 32.5), (19.6, 33.0)), False, "リセットまでもつ見込み"),
        # 週平均ではもつが、直近の消費が週次枠を使い切る速度である。  pyfltr: allow-comment
        (((96.0, 30.0), (100.0, 40.0)), True, "上限に達する見込み"),
    ],
)
def test_config_usage_window_forecast_matches_the_guard(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], observations, blocked, forecast
) -> None:
    from agent_toolkit._testing.config_support import _main

    for hours, percent in observations:
        _observe(monkeypatch, hours, percent)
    assert _main(tmp_path, "config", "usage") == 0
    lines = capsys.readouterr().out.splitlines()
    guard_line = next(line for line in lines if line.startswith("Claude 週次のペース保護:"))
    window_line = next(line for line in lines if line.startswith("Claude · ") and "週" in line.split(":")[0])
    assert ("現在停止中" in guard_line) is blocked
    assert forecast in guard_line
    assert f"見込み={forecast}" in window_line
