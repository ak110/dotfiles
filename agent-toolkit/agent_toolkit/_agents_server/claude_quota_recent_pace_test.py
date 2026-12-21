"""Claude週次枠の保護が直近の消費速度で止めるかの試験。  pyfltr: allow-comment"""

import pytest

from agent_toolkit._agents_server import backends, configured_model, manager_start
from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly
from agent_toolkit._atk.loop import cli
from agent_toolkit._common import claude_quota_guard

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


@pytest.fixture(autouse=True)
def _contract_without_five_hour_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """記録した観測に5時間枠があっても、週次のペース保護を確かめるため5時間枠の無い契約として扱う。  pyfltr: allow-comment"""
    monkeypatch.setattr(claude_quota_guard, "has_five_hour_window", lambda **_kwargs: False)


_HOUR = 3600
_WEEK = 7 * 24 * _HOUR
_START = 2_000_000_000
_RESET = _START + _WEEK


@pytest.fixture(autouse=True)
def _no_means_to_continue(monkeypatch: pytest.MonkeyPatch) -> None:
    """尽きる見込みで止まるのは、尽きた後に続ける手段がない時だけのため、手段がない環境で試す。  pyfltr: allow-comment"""
    monkeypatch.setattr(configured_model, "continuation_available", lambda _model_type: False)


def _observe(monkeypatch: pytest.MonkeyPatch, hours: float, percent: float) -> int:
    now = int(_START + hours * _HOUR)
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=_RESET - now, now=now)
    return now


def _decision(now: int) -> claude_quota_guard.GuardDecision:
    window, prediction = claude_quota_guard.observed(now=now)
    return claude_quota_guard.evaluate(prediction, window=window)


def test_stopped_consumption_after_heavy_start_allows_new_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    # 2026-12-15の観測に近い形: 週の前半に33%まで使い、直近4.6時間はほぼ消費していない。  pyfltr: allow-comment
    _observe(monkeypatch, 15.0, 32.5)
    now = _observe(monkeypatch, 19.6, 33.0)
    decision = _decision(now)
    assert not decision.blocked
    manager_start.check_claude_quota("execute")


@pytest.mark.parametrize(("first_hours", "first_percent"), [(15.0, 32.5), (12.0, 32.5)])
def test_gap_in_observations_keeps_the_recent_baseline(
    monkeypatch: pytest.MonkeyPatch, first_hours: float, first_percent: float
) -> None:
    # 起動要求の無い夜間などで観測が10時間以上空いても、週の平均へ戻らない。  pyfltr: allow-comment
    _observe(monkeypatch, first_hours, first_percent)
    assert not _decision(_observe(monkeypatch, 25.0, 33.0)).blocked


def test_process_loop_status_shows_the_reason_and_release(monkeypatch: pytest.MonkeyPatch) -> None:
    _observe(monkeypatch, 15.0, 32.5)
    assert cli.claude_guard_line(_observe(monkeypatch, 19.6, 33.0)) == "Claudeのペース保護: 新規起動を止めていない"
    now = _observe(monkeypatch, 20.1, 45.0)
    line = cli.claude_guard_line(now)
    assert "新規起動を停止中" in line and "理由 次回リセットより前に尽きる見込み" in line and "解除見込み" in line
    assert "着手済みの作業の仕上げは`claude_quota_override`を付けて起動できる" in line
    assert "不明" in cli.claude_guard_line(now + 3600)
    reached = cli.claude_guard_line(_observe(monkeypatch, 21.0, 100.0))
    assert "理由 上限到達" in reached and "claude_quota_override" not in reached


def test_process_loop_status_just_after_the_reset_does_not_ask_for_a_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    # 窓の開始直後は見込みを出せないが、観測は新しく起動も止めていない。  pyfltr: allow-comment
    now = _observe(monkeypatch, 1.0, 2.0)
    manager_start.check_claude_quota("execute")
    assert cli.claude_guard_line(now) == "Claudeのペース保護: 新規起動を止めていない"


def test_recent_consumption_that_exhausts_the_week_still_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    # 直近4.6時間で13%増えた速度では、余裕幅が0になる時刻より前に上限へ達する。  pyfltr: allow-comment
    _observe(monkeypatch, 15.0, 20.0)
    now = _observe(monkeypatch, 19.6, 33.0)
    decision = _decision(now)
    assert decision.blocked
    assert decision.reason == "pace"
    with pytest.raises(backends.StartCandidateUnavailable, match="Claudeの週の利用枠の保護により"):
        manager_start.check_claude_quota("execute")
    # 消費が止まれば、遅くとも直近の区間が過ぎた時点で解ける（二分探索の精度は1秒）。  pyfltr: allow-comment
    window, _prediction = claude_quota_guard.observed(now=now)
    assert window is not None
    released = claude_quota_guard.released_at(window, now=now)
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
    # 並行数の上限は`agents_concurrency`が持つ。  pyfltr: allow-comment
    _observe(monkeypatch, 15.0, 32.5)
    now = _observe(monkeypatch, 19.6, 33.0)
    for _ in range(3):
        manager_start.check_claude_quota("execute")
    # 起動した担当の消費で直近の速度が使い切る水準に達した観測が届くと、次の新規起動から止める。  pyfltr: allow-comment
    later = _observe(monkeypatch, 19.6 + 0.5, 40.0)
    assert later > now
    assert _decision(later).reason == "pace"
    with pytest.raises(backends.StartCandidateUnavailable, match="Claudeの週の利用枠の保護により"):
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


@pytest.mark.parametrize(
    ("observations", "kind"),
    [(((15.0, 32.5), (19.6, 33.0)), "sufficient"), (((96.0, 30.0), (100.0, 40.0)), "exhausted")],
)
def test_usage_screen_receives_the_guard_forecast(monkeypatch: pytest.MonkeyPatch, observations, kind) -> None:
    """利用枠の画面へ渡すClaude全体週次枠の見込みは、保護と`atk config usage`と同じ直近の速度で出す。  pyfltr: allow-comment"""
    from agent_toolkit._atk import config_usage
    from agent_toolkit._common import usage_observation

    now = [_observe(monkeypatch, hours, percent) for hours, percent in observations][-1]
    snapshot = config_usage.usage_display_snapshot(usage_observation.snapshot(include_history=True), {})
    (window,) = [item for item in snapshot["windows"] if item["engine"] == "claude" and item["window_id"] == "weekly_all"]
    _window, prediction = claude_quota_guard.observed(now=now)
    assert window["forecast"]["kind"] == kind == prediction.kind
