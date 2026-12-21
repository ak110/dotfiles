"""公式応答の単位・欠損・対象の違いを観測値へ保つ。"""

import contextlib
import datetime
import hashlib
import itertools
import json
import pathlib
import sys
import threading
import typing
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import (
    antigravity_usage,
    claude_usage_refresh,
    config_usage,
    launch_refresh,
    usage_refresh,
    weekly_schedule,
)
from agent_toolkit._atk.usage_refresh import _ActivityClock
from agent_toolkit._common import state_paths, usage_observation, usage_settings, windows_job
from agent_toolkit._common.claude_connection import Connection
from agent_toolkit._testing import isolation


@pytest.fixture(autouse=True)
def isolated_observations(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    isolation.allow_usage_refresh(monkeypatch)
    monkeypatch.setattr(usage_refresh.time, "time", lambda: 100.0)
    monkeypatch.setattr(usage_refresh, "_CLOCK", _ActivityClock())
    monkeypatch.setattr(usage_refresh, "_ACTIVE", {})
    monkeypatch.setattr(usage_refresh, "_SECONDS", {})


def test_usage_report_percent_and_extra_spend_are_distinct() -> None:
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {
                        "kind": "weekly_all",
                        "percent": 75,
                        "resets_at": "1970-01-01T01:00:00+00:00",
                        "group": "weekly",
                        "severity": "warning",
                        "is_active": False,
                    }
                ],
                "extra_usage": {
                    "is_enabled": True,
                    "used_credits": 200,
                    "monthly_limit": 1000,
                    "currency": "USD",
                    "utilization": 20,
                },
            }
        }
    )
    observed = usage_observation.snapshot()
    assert observed["windows"][0]["used_percent"] == 75
    assert observed["windows"][0]["resets_at"] == 3600
    assert observed["windows"][0]["group"] == "weekly"
    assert observed["windows"][0]["severity"] == "warning"
    assert observed["windows"][0]["is_active"] is False
    assert usage_settings.read_metadata("claude")["extra_usage_spend"] == 200
    assert usage_settings.read_metadata("claude")["extra_usage_utilization"] == 20


def test_sdk_fraction_is_converted_without_guessing_missing_value(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_refresh.record_claude_event({"rateLimitType": "five_hour", "utilization": 0.75, "resetsAt": 3600})
    assert usage_observation.snapshot()["windows"][0]["used_percent"] == 75
    monkeypatch.setattr(usage_refresh.time, "time", lambda: 101.0)
    usage_refresh.record_claude_event({"rateLimitType": "five_hour", "utilization": None, "resetsAt": 3600})
    assert usage_observation.snapshot()["windows"][0]["used_percent"] is None


def test_codex_keeps_multiple_limit_ids_and_account() -> None:
    usage_refresh.record_codex(
        {
            "accountId": "workspace",
            "rateLimitsByLimitId": {
                "codex": {"primary": {"usedPercent": 20, "resetsAt": 1000}},
                "other": {"secondary": {"usedPercent": None, "resetsAt": None}},
            },
        }
    )
    windows = usage_observation.snapshot()["windows"]
    assert {window["window_id"] for window in windows} == {"codex:primary", "other:secondary"}
    assert {window["account"] for window in windows} == {"workspace"}
    assert next(window for window in windows if window["window_id"] == "other:secondary")["used_percent"] is None


def test_codex_notification_retains_verified_account_and_contract() -> None:
    auth = {"account": {"email": "user@example.test"}, "workspaceRouting": {"chatgptAccountId": "workspace"}}
    usage_refresh.record_codex(
        {
            "rateLimits": {"primary": {"usedPercent": 20, "resetsAt": 1000}},
            "ordinaryUsageAllowed": False,
            "rateLimitResetCredits": {"availableCount": 1, "credits": []},
        },
        account=usage_refresh.codex_account(auth),
        contract="plan",
    )
    before = usage_settings.read_metadata("codex")
    usage_refresh.record_codex_notification(
        {"rateLimits": {"primary": {"usedPercent": 21, "resetsAt": 1000}}},
        account="workspace",
        contract="plan",
        observed_at=101,
    )
    usage_refresh.record_codex_notification(
        {"rateLimits": {"limitId": "other", "limitName": "Other", "primary": {"usedPercent": 81}}},
        account="workspace",
        contract="plan",
        observed_at=102,
    )
    windows = usage_observation.snapshot()["current_windows"]
    assert {(window["account"], window["contract"]) for window in windows} == {("workspace", "plan")}
    assert [(window["window_id"], window["used_percent"], window["observed_at"]) for window in windows] == [
        ("codex:primary", 21, 101),
        ("other:primary", 81, 102),
    ]
    assert usage_settings.read_metadata("codex") == before


def test_interleaved_windows_use_their_own_activity_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(usage_refresh.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(usage_refresh.time, "time", lambda: clock[0] + 100)
    monkeypatch.setattr(usage_refresh, "_CLOCK", _ActivityClock(tick=0))
    session = SimpleNamespace(
        session_id="active",
        engine="codex",
        model="model",
        effort="low",
        fast_mode=False,
        claude_connection=None,
        codex_model_provider="openai",
        status="running",
        cli_turn_state=None,
        usage_limit_first_at=None,
        awaiting_auto_resume=False,
    )
    usage_refresh.track_session(session)
    for at, name, used in [(10, "primary", 10), (20, "secondary", 1), (30, "primary", 20)]:
        clock[0] = at
        usage_refresh.record_codex(
            {
                "accountId": "a",
                "rateLimits": {
                    name: {
                        "usedPercent": used,
                        "resetsAt": 1000,
                        "windowDurationMins": 5 if name == "primary" else 60,
                    }
                },
            },
            contract="plan",
        )
    window = usage_observation.QuotaWindow("codex", "a", "codex:primary", 20, 1000, 130, contract="plan", duration_seconds=300)
    assert usage_observation.snapshot()["rates"][usage_observation.rate_key(window)] == 0.5


def test_cli_activity_excludes_post_exit_refresh_and_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(usage_refresh.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(usage_refresh.time, "time", lambda: clock[0] + 100)
    monkeypatch.setattr(usage_refresh, "_CLOCK", _ActivityClock(tick=0))

    def report(used: int) -> None:
        usage_refresh.record_codex(
            {"accountId": "a", "rateLimits": {"primary": {"usedPercent": used, "resetsAt": 1000}}}, contract="plan"
        )

    def refreshed() -> None:
        clock[0] = 25
        report(20)

    monkeypatch.setattr(usage_refresh, "ensure_fresh", refreshed)
    with usage_refresh.cli_activity("codex", "chosen", "low", "openai", service_tier="priority"):
        report(10)
        clock[0] = 20
    observed = usage_observation.snapshot()
    assert list(observed["rates"].values()) == [0.5]
    clock[0] = 1000
    report(20)
    assert not usage_observation.snapshot()["rates"]


def test_refresh_cache_reuses_one_observation_until_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    calls = []
    monkeypatch.setattr(usage_refresh.time, "time", lambda: clock[0])

    def refresh(**kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(usage_refresh, "refresh", refresh)
    usage_refresh.ensure_fresh()
    clock[0] = 101
    usage_refresh.ensure_fresh()
    assert len(calls) == 1
    clock[0] = 401
    usage_refresh.ensure_fresh()
    assert len(calls) == 2


@pytest.mark.parametrize("auth", [None, "not-json", "{}", '{"email":"changed@example.test","subscriptionType":"plan"}'])
def test_failed_refresh_preserves_verified_identity_unless_account_changed(
    monkeypatch: pytest.MonkeyPatch, auth: str | None
) -> None:
    usage_settings.record_metadata("claude", {"account": "known", "contract": "plan"})
    usage_observation.observe(
        [usage_observation.QuotaWindow("claude", "known", "weekly", 70, 1000, 100, contract="plan")],
        setting_signature="A",
        active_seconds=0,
    )

    async def unavailable(*_args, **_kwargs):
        raise ValueError("synthetic read failure")

    def run(argv, **_kwargs):
        return SimpleNamespace(returncode=0 if auth is not None and "auth" in argv else 1, stdout=auth or "")

    monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", unavailable)
    monkeypatch.setattr(
        usage_refresh.claude_connection,
        "candidates",
        lambda *_args, **_kwargs: SimpleNamespace(connections=[SimpleNamespace(kind="subscription")]),
    )
    monkeypatch.setattr(usage_refresh.claude_connection, "connection_environment", lambda *_args: {})
    monkeypatch.setattr(usage_refresh.claude_connection, "isolation_keys", lambda *_args: frozenset())
    monkeypatch.setattr(claude_usage_refresh.claude_settings, "merge_settings", lambda *_args, **_kwargs: "{}")
    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    assert usage_refresh.refresh(quiet=True)
    windows = usage_observation.snapshot()["windows"]
    assert windows[0]["observed_at"] == 100
    changed = auth is not None and auth.startswith('{"email"')
    # 認証境界の回帰を、表示対象の選別まで通す。
    assert bool(config_usage.profile_windows({"windows": windows})) is not changed
    if not changed:
        assert usage_settings.read_metadata("claude")["account"] == "known"


def test_refresh_uses_explicit_authentication_after_parent_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """親がOAuthを退避しても、候補判定と両読取コマンドは明示した同じ認証を使う。"""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_CONNECTIONS", "subscription")
    environments = []

    async def unavailable(*_args, **_kwargs):
        raise ValueError("synthetic Codex unavailable")

    def run(argv, **kwargs):
        environments.append(kwargs["env"])
        content = (
            '{"email":"synthetic@example.test","subscriptionType":"plan"}'
            if "auth" in argv
            else '{"usage_report":{"rate_limits":{"limits":[{"kind":"weekly","percent":75}]}}}'
        )
        return SimpleNamespace(returncode=0, stdout=content)

    monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", unavailable)
    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    usage_refresh.ensure_fresh(force=True, environment={"CLAUDE_CODE_OAUTH_TOKEN": "synthetic-oauth"})
    assert len(environments) == 2
    assert all(environment["CLAUDE_CODE_OAUTH_TOKEN"] == "synthetic-oauth" for environment in environments)
    assert usage_observation.snapshot()["windows"][0]["used_percent"] == 75


def test_claude_refresh_shares_only_fresh_matching_account_and_respects_force(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [100.0]
    account = ["first@example.test"]
    calls: list[str] = []

    def run(argv, **_kwargs):
        if "auth" in argv:
            calls.append("auth")
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"email": account[0], "organization": "test", "subscriptionType": "pro"})
            )
        calls.append("usage")
        limit = {"kind": "weekly_all", "percent": calls.count("usage"), "resets_at": 135}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"usage_report": {"rate_limits": {"limits": [limit]}}}))

    monkeypatch.setattr(usage_refresh.time, "time", lambda: clock[0])
    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    environment = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    chosen = Connection("subscription")
    first = claude_usage_refresh.refresh_claude(chosen, environment)
    clock[0] += 1
    assert claude_usage_refresh.refresh_claude(chosen, environment) == first
    assert calls == ["auth", "usage", "auth"]
    forced = claude_usage_refresh.refresh_claude(chosen, environment, force=True)
    assert forced[0].used_percent == 2
    account[0] = "second@example.test"
    different = claude_usage_refresh.refresh_claude(chosen, environment)
    assert different[0].account != forced[0].account
    assert different[0].used_percent == 3
    clock[0] = 132.0
    assert claude_usage_refresh.refresh_claude(chosen, environment)[0].used_percent == 4
    other_home = {"CLAUDE_CONFIG_DIR": str(tmp_path / "other")}
    assert claude_usage_refresh.refresh_claude(chosen, other_home)[0].used_percent == 5
    clock[0] = 135.0
    assert claude_usage_refresh.refresh_claude(chosen, environment)[0].used_percent == 6
    assert calls.count("usage") == 6


def test_concurrent_claude_refresh_for_one_account_reads_usage_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_ready = threading.Barrier(2)
    requests: list[list[str]] = []

    def run(argv, **_kwargs):
        requests.append(argv)
        if "auth" in argv:
            auth_ready.wait()
            return SimpleNamespace(
                returncode=0, stdout='{"email":"same@example.test","organization":"test","subscriptionType":"pro"}'
            )
        return SimpleNamespace(
            returncode=0,
            stdout='{"usage_report":{"rate_limits":{"limits":[{"kind":"weekly_all","percent":75,"resets_at":1000}]}}}',
        )

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    chosen = Connection("subscription")
    environment = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claude_usage_refresh.refresh_claude, chosen, environment) for _ in range(2)]
        first, second = [future.result(timeout=10) for future in futures]
    assert first == second and first[0].used_percent == 75
    assert sum("/usage" in argv for argv in requests) == 1
    assert sum("auth" in argv for argv in requests) == 2


def test_claude_refresh_separates_proxy_configuration(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def run(argv, **kwargs):
        if "auth" in argv:
            return SimpleNamespace(
                returncode=0, stdout='{"email":"same@example.test","organization":"test","subscriptionType":"pro"}'
            )
        observed.append(kwargs["env"]["HTTPS_PROXY"])
        limit = {"kind": "weekly_all", "percent": len(observed)}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"usage_report": {"rate_limits": {"limits": [limit]}}}))

    observed: list[str] = []
    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    chosen = Connection("subscription")
    first = {"CLAUDE_CONFIG_DIR": str(tmp_path), "HTTPS_PROXY": "http://one.example.test"}
    second = {**first, "HTTPS_PROXY": "http://two.example.test"}
    bypass = {**second, "no_proxy": "*"}
    private = {**first, "HTTPS_PROXY": "http://synthetic:dummy@proxy.example.test"}
    assert claude_usage_refresh.refresh_claude(chosen, first)[0].used_percent == 1
    assert claude_usage_refresh.refresh_claude(chosen, second)[0].used_percent == 2
    assert claude_usage_refresh.refresh_claude(chosen, first)[0].used_percent == 1
    assert claude_usage_refresh.refresh_claude(chosen, second)[0].used_percent == 2
    assert claude_usage_refresh.refresh_claude(chosen, bypass)[0].used_percent == 3
    assert claude_usage_refresh.refresh_claude(chosen, private)[0].used_percent == 4
    assert claude_usage_refresh.refresh_claude(chosen, private)[0].used_percent == 5
    assert len(observed) == 5


def test_failed_claude_usage_is_not_sent_twice(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def run(argv, **_kwargs):
        if "auth" in argv:
            return SimpleNamespace(returncode=0, stdout='{"email":"same@example.test","subscriptionType":"pro"}')
        nonlocal attempts
        attempts += 1
        raise OSError("synthetic failure")

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    with pytest.raises(OSError, match="synthetic failure"):
        claude_usage_refresh.refresh_claude(Connection("subscription"), {"CLAUDE_CONFIG_DIR": str(tmp_path)})
    assert attempts == 1


@pytest.mark.parametrize(
    ("next_read", "keep"),
    [
        ({"accountId": "workspace"}, True),
        ({"workspaceRouting": {"chatgptAccountId": "workspace"}}, True),
        ({"accountId": "other"}, False),
        ({"accountId": "unknown:1"}, False),
        ({}, False),
    ],
)
@pytest.mark.asyncio
async def test_codex_permission_account_tracks_identified_account(next_read, keep, tmp_path) -> None:
    async def request(method, _params):
        if method == "account/read":
            return {
                "account": {"email": "user@example.test", "type": "chatgpt"},
                "workspaceRouting": {"chatgptAccountId": "workspace"},
            }
        return {"accountId": "workspace"}

    await usage_refresh.read_codex_usage(request)
    permission = usage_settings.read_metadata("codex")["permission_account"]
    assert permission == hashlib.sha256(b"user@example.test").hexdigest()
    assert b"user@example.test" not in (tmp_path / "usage-observations.sqlite3").read_bytes()
    usage_refresh.record_codex(next_read)
    assert usage_settings.read_metadata("codex")["permission_account"] == (permission if keep else "")


def test_codex_stores_projected_details_and_weekly_selection(tmp_path) -> None:
    weekly = {"windowDurationMins": 10080, "usedPercent": 20, "resetsAt": 1000}
    usage_refresh.record_codex(
        {
            "ordinaryUsageAllowed": False,
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": weekly,
                    "secondary": {**weekly, "resetsAt": 2000},
                    "spendControlReached": True,
                    "rateLimitReachedType": "weekly",
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "1.5", "id": "private-credit"},
                },
            },
            "rateLimitResetCredits": {
                "availableCount": 0,
                "credits": [{"resetType": "codexRateLimits", "status": "used", "id": "private-reset", "expiresAt": "unknown"}],
            },
        }
    )
    metadata = usage_settings.read_metadata("codex")
    assert metadata["weekly_window"] == {"window_id": "codex:primary", "resets_at": 1000}
    assert metadata["ordinaryUsageAllowed"] is False
    assert metadata["spendControlReached"] is True
    assert metadata["rateLimitReachedType"] == "weekly"
    assert metadata["credits"] == {"hasCredits": True, "unlimited": False, "balance": "1.5"}
    assert metadata["reset_available_count"] == 0
    assert metadata["reset_credit_details"] == [{"resetType": "codexRateLimits", "status": "used"}]
    assert b"private-" not in (tmp_path / "usage-observations.sqlite3").read_bytes()


def test_weekly_validation_failure_does_not_discard_observation() -> None:
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "primary": {"windowDurationMins": 10080, "usedPercent": 20, "resetsAt": "1970-01-01T01:00:00+00:00"},
            },
        }
    )
    assert usage_settings.read_metadata("codex")["weekly_window"] is None
    windows = usage_observation.snapshot()["current_windows"]
    assert [(row["used_percent"], row["resets_at"]) for row in windows] == [(20, 3600)]


def test_weekly_restarts_from_the_observed_reset_when_claude_does_not_report_plan(monkeypatch):
    moment = datetime.datetime(2026, 1, 9, 17, tzinfo=datetime.UTC)
    reset = moment - datetime.timedelta(hours=13)
    monkeypatch.setattr(usage_refresh.time, "time", moment.timestamp)
    data = {"email": "synthetic@example.test", "loggedIn": True}

    def run(argv, **_kwargs):
        if "auth" in argv:
            content = data
        else:
            content = {
                "usage_report": {
                    "rate_limits": {
                        "limits": [
                            {"kind": "weekly_all", "percent": 1, "resets_at": reset.isoformat()},
                        ]
                    }
                }
            }
        return SimpleNamespace(returncode=0, stdout=json.dumps(content))

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    selected = usage_refresh.claude_connection.Connection("inherit")
    windows = claude_usage_refresh.refresh_claude(selected, None)
    assert windows[0].contract.startswith("unknown")
    assert weekly_schedule.latest_scheduled_slot(moment) == reset + datetime.timedelta(hours=12)
    monkeypatch.setattr(usage_refresh.time, "time", lambda: moment.timestamp() + 10)
    assert claude_usage_refresh.claude_account_matches(selected, None)
    data["email"] = "different@example.test"
    assert not claude_usage_refresh.claude_account_matches(selected, None)
    data.update(email="synthetic@example.test", subscriptionType="new-plan")
    usage_settings.record_metadata("claude", {"contract": "old-plan"})
    assert not claude_usage_refresh.claude_account_matches(selected, None)


def test_claude_account_key_ignores_the_config_directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def run(argv, **_kwargs):
        if "auth" in argv:
            return SimpleNamespace(
                returncode=0, stdout='{"email":"same@example.test","organization":"test","subscriptionType":"pro"}'
            )
        return SimpleNamespace(returncode=0, stdout=json.dumps({"usage_report": {"rate_limits": {"limits": []}}}))

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    profiles = []
    for name in ("first", "second"):
        claude_usage_refresh.refresh_claude(Connection("subscription"), {"CLAUDE_CONFIG_DIR": str(tmp_path / name)})
        profiles.append(usage_settings.read_metadata("claude"))
    assert profiles[0]["account"] != profiles[1]["account"]
    assert profiles[0]["account_key"] == profiles[1]["account_key"]


def test_claude_report_fetches_keep_each_accounts_latest_in_every_save_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saves = {
        "a-100": (
            "account-a",
            100.0,
            [{"kind": "weekly_all", "percent": 2}, {"kind": "seven_day_overage_included", "percent": 5}],
        ),
        "a-200": ("account-a", 200.0, [{"kind": "weekly_all", "percent": 3}]),
        "a-failed": ("account-a", 250.0, []),
        "b-150": ("account-b", 150.0, [{"kind": "weekly_all", "percent": 4}]),
    }
    for index, order in enumerate(itertools.permutations(saves)):
        root = tmp_path / str(index)
        monkeypatch.setattr(state_paths, "state_dir", lambda root=root: root)
        monkeypatch.setattr(usage_observation, "state_dir", lambda root=root: root)
        usage_settings.record_metadata("claude", {"account": "account-a", "contract": "max"})
        usage_observation.observe(
            [usage_observation.QuotaWindow("claude", "account-a", "seven_day_overage_included", 30, 9e12, 90)],
            setting_signature="old",
            active_seconds=0,
        )
        for name in order:
            account, at, rows = saves[name]
            monkeypatch.setattr(usage_refresh.time, "time", lambda at=at: at)
            usage_refresh.record_claude_report({"rate_limits": {"limits": rows}}, account=account)
        assert config_usage.report_fetch("account-a") == {"at": 200.0, "windows": [["weekly_all", "all"]]}, order
        assert (config_usage.report_fetch("account-b") or {}).get("at") == 150.0, order
        observed = usage_observation.snapshot(include_history=True)
        shown = config_usage.display_windows(config_usage.profile_windows(observed), observed["history"])
        assert "seven_day_overage_included" not in {row["window_id"] for row in shown}, order


@pytest.mark.parametrize("second_complete", [True, False])
def test_concurrent_claude_report_fetches_keep_each_accounts_boundary(
    monkeypatch: pytest.MonkeyPatch, second_complete: bool
) -> None:
    usage_settings.record_metadata("claude", {"account": "account-a", "contract": "max"})
    usage_observation.observe(
        [usage_observation.QuotaWindow("claude", "account-a", "seven_day_overage_included", 30, 9e12, 1)],
        setting_signature="old",
        active_seconds=0,
    )
    # pyfltr: allow-comment 2つの取得の読み取りを、毎回もう一方と同じ時点にそろえる。ロック内で待つ側は時間切れで進む。
    barrier = threading.Barrier(2, timeout=0.3)
    read = usage_settings.read_settings

    def paired_read() -> dict:
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return read()

    monkeypatch.setattr(usage_settings, "read_settings", paired_read)
    complete = [{"kind": "session", "percent": 1}, {"kind": "weekly_all", "percent": 2}]
    reports = {"account-a": complete, "account-b": complete if second_complete else [{"percent": 3}]}
    with ThreadPoolExecutor(2) as pool:
        list(
            pool.map(
                lambda item: usage_refresh.record_claude_report({"rate_limits": {"limits": item[1]}}, account=item[0]),
                reports.items(),
            )
        )
    monkeypatch.setattr(usage_settings, "read_settings", read)
    assert config_usage.report_fetch("account-a") is not None
    assert (config_usage.report_fetch("account-b") is not None) is second_complete
    observed = usage_observation.snapshot(include_history=True)
    shown = config_usage.display_windows(config_usage.profile_windows(observed), observed["history"])
    assert "seven_day_overage_included" not in {row["window_id"] for row in shown}


@pytest.mark.parametrize(
    ("rows", "updated"),
    [
        ([{"kind": "session", "percent": 1}, {"kind": "weekly_all", "percent": 2}], True),
        ([], False),
        ([{"kind": "weekly_all", "percent": 2}, "broken"], False),
        ([{"kind": "weekly_all", "percent": 2}, {"percent": 3}], False),
    ],
)
def test_claude_report_fetch_is_recorded_only_for_complete_reports(rows, updated) -> None:
    usage_settings.record_metadata("claude", {"account": "example-claude", "contract": "max"})
    usage_refresh.record_claude_report({"rate_limits": {"limits": rows}})
    fetch = config_usage.report_fetch("example-claude")
    if updated:
        assert isinstance(fetch, dict)
        assert fetch["windows"] == [["session", "all"], ["weekly_all", "all"]]
    else:
        assert fetch is None


def test_antigravity_usage_launch_does_not_raise_windows_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    launches: list[dict[str, typing.Any]] = []

    def run(argv, **kwargs):
        launches.append(kwargs)
        return SimpleNamespace(returncode=0, stdout='{"status":"SUCCESS","command":{"name":"usage","data":{"groups":[]}}}')

    monkeypatch.delenv(usage_refresh.DISABLE_USAGE_REFRESH_ENV, raising=False)
    monkeypatch.setattr(antigravity_usage.shutil, "which", lambda _name: "agy")
    monkeypatch.setattr(antigravity_usage.process_tree, "run_with_timeout", run)
    assert antigravity_usage.read_antigravity_usage() == []
    (options,) = launches
    windows = sys.platform == "win32"
    assert options["env"].get("AGY_CLI_DISABLE_AUTO_UPDATE") == ("true" if windows else None)
    assert options["creationflags"] == (windows_job.CREATE_NO_WINDOW if windows else 0)


def test_launch_refresh_skips_fetch_within_retry_window_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(usage_refresh.time, "monotonic", lambda: clock[0])
    calls: list[str] = []

    def failing() -> None:
        calls.append("fetch")
        raise ValueError("回線の切断")

    assert launch_refresh.refresh_for_launch("claude", failing) is False
    assert launch_refresh.refresh_for_launch("claude", failing) is False
    assert calls == ["fetch"], "失敗の直後の起動は取得を待たない"
    assert launch_refresh.refresh_for_launch("agy", failing) is False
    assert calls == ["fetch", "fetch"], "間隔は製品ごとに数える"
    clock[0] += launch_refresh.LAUNCH_RETRY_SECONDS
    assert launch_refresh.refresh_for_launch("claude", lambda: calls.append("ok")) is True
    assert launch_refresh.refresh_for_launch("claude", failing) is False
    assert calls == ["fetch", "fetch", "ok", "fetch"], "成功した後は間隔を持ち越さない"
    assert launch_refresh.LAUNCH_RETRY_SECONDS < usage_observation.FRESH_SECONDS


def test_launch_refresh_failure_does_not_hold_back_display_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """画面でユーザーが押した再取得は、起動の判定の失敗の間隔に関わらず取得する。  pyfltr: allow-comment"""
    refreshed: list[bool] = []

    def failing() -> None:
        raise OSError("接続できない")

    for product in ("claude", "codex", "agy"):
        launch_refresh.refresh_for_launch(product, failing)
    monkeypatch.setattr(usage_refresh, "refresh", lambda **kwargs: refreshed.append(kwargs["force"]) or [])
    usage_refresh.refresh_for_display(force=True)
    assert refreshed == [True]


def test_concurrent_launch_refreshes_share_one_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    started = threading.Event()
    calls: list[str] = []
    waiting = threading.Semaphore(0)

    class _JoinedEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waiting.release()
            return super().wait(timeout)

    flight = launch_refresh._LaunchFlight
    monkeypatch.setattr(launch_refresh, "_LaunchFlight", lambda: flight(done=_JoinedEvent()))

    def fetch() -> None:
        calls.append("fetch")
        started.set()
        assert release.wait()

    with ThreadPoolExecutor(max_workers=4) as executor:
        owner = executor.submit(launch_refresh.refresh_for_launch, "agy", fetch)
        assert started.wait()
        joined = [executor.submit(launch_refresh.refresh_for_launch, "agy", fetch) for _ in range(3)]
        for _ in joined:
            assert waiting.acquire()
        release.set()
        results = [owner.result(5), *(future.result(5) for future in joined)]
    assert calls == ["fetch"], "同時の取り直しは取得を1回に合流する"
    assert results == [True] * 4


def test_fable_limited_right_is_reobserved_inside_the_shared_weekly_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable限定のリセット権の行使後は、取り直した観測だけで週枠と5時間枠を置き換える。  pyfltr: allow-comment

    2026-12-10確認の公式説明の例: 共有週枠80%のうちFableが50ポイントなら、行使後の週枠は30%で、5時間枠は全体が戻る。
    Fableの枠は共有週枠の内数として表示し、起動の判定は共有週枠で行う。atkは権利を行使しない。
    """
    from agent_toolkit._common import claude_quota_guard, usage_forecast

    fable = {"model": {"display_name": "Fable"}}
    week_end = 600_000
    usage_settings.record_metadata("claude", {"account": "team-premium", "contract": "team"})

    def report(session: float, weekly: float, fable_used: float, session_end: float) -> None:
        rows = [
            {"kind": "session", "percent": session, "resets_at": session_end},
            {"kind": "weekly_all", "percent": weekly, "resets_at": week_end},
            {"kind": "weekly_scoped", "percent": fable_used, "resets_at": week_end, "scope": fable},
        ]
        usage_refresh.record_claude_report({"rate_limits": {"limits": rows}}, account="team-premium", contract="team")

    def readings(now: float) -> tuple[usage_forecast.MatchedWindow, usage_forecast.MatchedWindow]:
        observed = {"windows": usage_observation.latest_windows("claude", "team-premium")}
        profile = usage_settings.read_metadata("claude")
        weekly = usage_forecast.claude_weekly_window(observed, profile)
        five_hour = usage_forecast.claude_five_hour_window(observed, profile)
        assert weekly is not None and five_hour is not None
        assert claude_quota_guard.observed(now=now)[0] == weekly
        return weekly, five_hour

    report(90, 80, 50, 5_000)
    weekly, five_hour = readings(100.0)
    assert (weekly["used_percent"], five_hour["used_percent"]) == (80, 90)

    monkeypatch.setattr(usage_refresh.time, "time", lambda: 200.0)
    report(0, 30, 0, 18_240)
    weekly, five_hour = readings(200.0)
    assert (weekly["used_percent"], weekly["resets_at"]) == (30, week_end), "週の解除予定は変わらない"
    assert (five_hour["used_percent"], five_hour["resets_at"]) == (0, 18_240)
    names = {
        config_usage._window_display_name(config_usage.normalized_window(window))
        for window in usage_observation.latest_windows("claude", "team-premium")
    }
    assert "週 · Fable（全体の週の利用枠の内数）" in names
