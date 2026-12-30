from __future__ import annotations

import json
import pathlib
import threading
import time

import pytest

from agent_toolkit._agents_server import backends, launch_admission
from agent_toolkit._atk import claude_usage_refresh, config_resolution, launch_refresh, usage_refresh
from agent_toolkit._common import claude_quota_guard, storage_locations, usage_settings
from agent_toolkit._testing import isolation

_EMAIL = "someone@example.com"
_NOW = 2_000_000_000.0
_DAY = 86400.0


class _Usage:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.now = _NOW
        self.percent = 5.0
        self.release = threading.Event()
        self.finished = threading.Event()
        self.calls = 0
        monkeypatch.setattr(time, "time", lambda: self.now)
        monkeypatch.setattr(claude_usage_refresh, "refresh_claude", self._fetch)

    def _fetch(self, *_args: object, **_options: object) -> None:
        self.calls += 1
        assert self.release.wait(60)
        self.report()
        self.finished.set()

    def report(self, *, resets_at: float = _NOW + 6 * _DAY, extra: bool = False) -> None:
        window = {"percent": self.percent, "resets_at": resets_at}
        limits = [
            {"kind": "weekly_all", **window},
            {"kind": "weekly_scoped", **window, "scope": {"model": {"display_name": "Fable"}}},
        ]
        usage_refresh.record_claude_report(
            {"rate_limits": {"limits": limits, "extra_usage": {"is_enabled": extra}}}, account="account", contract="team"
        )

    def judge(self) -> bool:
        if "subscription" not in config_resolution.allocation_kinds("claude"):
            return False
        try:
            launch_admission.check_claude_quota("execute", new_work=False)
        except backends.StartCandidateUnavailable:
            return False
        return config_resolution.subscription_covers_model("claude", "fable")


def _login(email: str, organization: str = "team-a") -> None:
    path = storage_locations.home() / ".claude.json"
    path.write_text(json.dumps({"oauthAccount": {"emailAddress": email, "organizationUuid": organization}}), encoding="utf-8")


@pytest.fixture(name="usage")
def _usage(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> _Usage:
    assert storage_locations.home().is_relative_to(tmp_path)
    storage_locations.home().mkdir(parents=True, exist_ok=True)
    isolation.allow_usage_refresh(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-subscription")
    usage = _Usage(monkeypatch)
    _login(_EMAIL)
    key = claude_usage_refresh.claude_account_key(_EMAIL, "team-a")
    usage_settings.record_metadata("claude", {"account": "account", "contract": "team", "account_key": key})
    usage.report()
    return usage


def test_a_permitted_launch_does_not_wait_for_the_refresh(usage: _Usage) -> None:
    usage.now += claude_quota_guard.STALE_SECONDS + 60
    observed_at = usage_settings.read_metadata("claude")["billing_observed_at"]
    with launch_refresh.waiting("background"):
        assert usage.judge()
        assert usage_settings.read_metadata("claude")["billing_observed_at"] == observed_at, "取り直しは終わっていない前提"
        usage.percent = 100.0
        usage.release.set()
        assert usage.finished.wait(60)
        assert usage.calls == 1, "3つの判定は1回の取得を共有する"
        assert not usage.judge(), "次の判定は新しい観測を使う"


def test_a_login_record_replaced_during_the_judgement_does_not_refuse(usage: _Usage, monkeypatch: pytest.MonkeyPatch) -> None:
    usage.now += claude_quota_guard.STALE_SECONDS + 60
    answers = iter([True])
    monkeypatch.setattr(claude_usage_refresh, "same_login", lambda _profile: next(answers, False))
    with launch_refresh.waiting("leave"):
        assert "subscription" in config_resolution.allocation_kinds("claude")


def test_a_caller_that_ends_soon_leaves_the_refresh_to_the_runner(usage: _Usage) -> None:
    usage.now += claude_quota_guard.STALE_SECONDS + 60
    with launch_refresh.waiting("leave"):
        assert usage.judge()
    assert usage.calls == 0


@pytest.mark.parametrize(
    "change", ["account", "organization", "unknown_login", "reset", "reached", "extra", "old", "missing", "other_caller"]
)
def test_an_undecidable_observation_is_refreshed_before_the_judgement(
    usage: _Usage, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setattr(claude_usage_refresh, "refresh_claude_later", lambda: None)
    waited = claude_quota_guard.STALE_SECONDS + 60
    mode: launch_refresh.Waiting = "background"
    usage.now += 1
    match change:
        case "account":
            _login("other@example.com")
        case "organization":
            _login(_EMAIL, "team-b")
        case "unknown_login":
            (storage_locations.home() / ".claude.json").unlink()
        case "reset":
            usage.report(resets_at=_NOW + 60)
        case "reached":
            usage.percent = 100.0
            usage.report()
        case "extra":
            usage.report(extra=True)
        case "old":
            waited = launch_refresh.RECENT_SECONDS + 60
        case "missing":
            usage_settings.record_metadata("claude", {"account": "new-account", "contract": "team"})
        case _:
            mode = "wait"
    usage.now += waited
    usage.percent = 5.0
    usage.release.set()
    with launch_refresh.waiting(mode):
        config_resolution.allocation_kinds("claude")
        launch_admission.check_claude_quota("execute", new_work=False)
    assert usage.calls >= 1
    assert usage_settings.read_metadata("claude")["billing_observed_at"] == usage.now


def test_a_failed_background_refresh_is_not_repeated_at_once(usage: _Usage, monkeypatch: pytest.MonkeyPatch) -> None:
    usage.now += claude_quota_guard.STALE_SECONDS + 60
    failed = threading.Event()
    calls: list[str] = []

    def failing(*_args: object, **_options: object) -> None:
        calls.append("fetch")
        raise ValueError("/usageが終了1で失敗した")

    finish = launch_refresh._finish_launch_refresh

    def finished(product: str, key: tuple[str, str, str] | None, error: BaseException | None) -> bool:
        result = finish(product, key, error)
        failed.set()
        return result

    monkeypatch.setattr(claude_usage_refresh, "refresh_claude", failing)
    monkeypatch.setattr(launch_refresh, "_finish_launch_refresh", finished)
    with launch_refresh.waiting("background"):
        assert usage.judge()
        assert failed.wait(60)
        assert usage.judge()
    assert calls == ["fetch"]
