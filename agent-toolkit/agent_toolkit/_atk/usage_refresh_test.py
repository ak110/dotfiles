import asyncio
import datetime
import hashlib
import itertools
import json
import pathlib
import subprocess
import sys
import threading
import typing
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import (
    antigravity_usage,
    claude_connection,
    claude_usage_refresh,
    config_usage,
    launch_refresh,
    usage_failures,
    usage_refresh,
    weekly_schedule,
)
from agent_toolkit._common import file_lock, process_tree, state_paths, usage_observation, usage_settings, windows_job
from agent_toolkit._common.claude_connection import Connection
from agent_toolkit._testing import claude_usage, fixed_responses, isolation


@pytest.fixture(autouse=True)
def isolated_observations(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    isolation.allow_usage_refresh(monkeypatch)
    monkeypatch.setattr(usage_refresh.time, "time", lambda: 100.0)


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


@pytest.mark.parametrize(("engine", "expected"), [("claude", 1), ("codex", 1), ("agy", 0)])
def test_cli_exit_refreshes_quota(monkeypatch: pytest.MonkeyPatch, engine: str, expected: int) -> None:
    refreshed: list[str] = []
    monkeypatch.setattr(usage_refresh, "ensure_fresh", lambda: refreshed.append(engine))
    with usage_refresh.cli_activity(engine):
        assert not refreshed
    assert len(refreshed) == expected


def test_refresh_cache_reuses_one_observation_until_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    calls = []
    monkeypatch.setattr(usage_refresh.time, "time", lambda: clock[0])

    def refresh(**kwargs):
        calls.append(kwargs)
        return usage_refresh.RefreshResult([])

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
    )

    async def unavailable(*_args, **_kwargs):
        raise ValueError("synthetic read failure")

    def run(argv, **_kwargs):
        return SimpleNamespace(returncode=0 if auth is not None and "auth" in argv else 1, stdout=auth or "")

    monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", unavailable)
    fixed_responses.connections(monkeypatch, claude_connection.Candidates((claude_connection.Connection("subscription"),)))
    monkeypatch.setattr(usage_refresh.claude_connection, "connection_environment", lambda *_args: {})
    monkeypatch.setattr(usage_refresh.claude_connection, "isolation_keys", lambda *_args: frozenset())
    monkeypatch.setattr(claude_usage_refresh.claude_settings, "merge_settings", lambda *_args, **_kwargs: "{}")
    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    assert usage_refresh.refresh(quiet=True).failures
    windows = usage_observation.snapshot()["windows"]
    assert windows[0]["observed_at"] == 100
    changed = auth is not None and auth.startswith('{"email"')
    assert bool(config_usage.profile_windows({"windows": windows})) is not changed
    if not changed:
        assert usage_settings.read_metadata("claude")["account"] == "known"


def test_refresh_uses_explicit_authentication_after_parent_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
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
            else claude_usage.usage_output({"limits": [{"kind": "weekly", "percent": 75}]})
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
        return SimpleNamespace(returncode=0, stdout=claude_usage.usage_output({"limits": [limit]}))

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
            stdout=claude_usage.usage_output({"limits": [{"kind": "weekly_all", "percent": 75, "resets_at": 1000}]}),
        )

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    chosen = Connection("subscription")
    environment = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claude_usage_refresh.refresh_claude, chosen, environment) for _ in range(2)]
        first, second = [future.result() for future in futures]
    assert first == second and first[0].used_percent == 75
    assert sum("--input-format" in argv for argv in requests) == 1
    assert sum("auth" in argv for argv in requests) == 2


def test_claude_refresh_separates_proxy_configuration(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def run(argv, **kwargs):
        if "auth" in argv:
            return SimpleNamespace(
                returncode=0, stdout='{"email":"same@example.test","organization":"test","subscriptionType":"pro"}'
            )
        observed.append(kwargs["env"]["HTTPS_PROXY"])
        limit = {"kind": "weekly_all", "percent": len(observed)}
        return SimpleNamespace(returncode=0, stdout=claude_usage.usage_output({"limits": [limit]}))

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


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    ("failure", "timed_out"),
    [
        (subprocess.TimeoutExpired("claude", 30), True),
        (process_tree.ReclaimError([], [], context="試験"), True),
        (ValueError("synthetic failure"), False),
    ],
)
def test_claude_refreshes_waiting_for_a_failed_one_do_not_start_another(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, force: bool, failure: Exception, timed_out: bool
) -> None:
    clock = [100.0]
    monkeypatch.setattr(usage_refresh.time, "time", lambda: clock[0])
    everyone_asked = threading.Barrier(3)
    starts: list[float] = []

    def run(argv, **_kwargs):
        if "auth" in argv:
            if clock[0] == 100:
                everyone_asked.wait()
            return SimpleNamespace(returncode=0, stdout='{"email":"same@example.test","subscriptionType":"pro"}')
        starts.append(clock[0])
        if len(starts) == 1:
            clock[0] = 130
            raise failure
        return SimpleNamespace(returncode=0, stdout=claude_usage.usage_output({"limits": [{"kind": "weekly_all"}]}))

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)

    def refresh() -> list[usage_observation.QuotaWindow]:
        return claude_usage_refresh.refresh_claude(
            Connection("subscription"), {"CLAUDE_CONFIG_DIR": str(tmp_path)}, force=force
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        errors = [future.exception() for future in [pool.submit(refresh) for _ in range(3)]]
    assert starts == [100]
    assert all(isinstance(error, claude_usage_refresh.TIMEOUT_ERRORS) is timed_out for error in errors)
    assert all(isinstance(error, (*claude_usage_refresh.TIMEOUT_ERRORS, ValueError)) for error in errors)
    clock[0] = 131
    assert refresh()
    assert starts == [100, 131]


def test_claude_refresh_does_not_start_beside_one_that_keeps_the_lock(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    starts: list[list[str]] = []

    def run(argv, **_kwargs):
        if "auth" not in argv:
            starts.append(argv)
        return SimpleNamespace(returncode=0, stdout='{"email":"same@example.test","subscriptionType":"pro"}')

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    monkeypatch.setattr(claude_usage_refresh, "_CLAUDE_USAGE_TIMEOUT_SECONDS", 0)
    usage_settings.record_metadata("claude", {})
    with usage_settings.settings_path().with_suffix(".claude-refresh.lock").open("a+b") as held:
        file_lock.acquire_lock(held)
        with pytest.raises(TimeoutError):
            claude_usage_refresh.refresh_claude(Connection("subscription"), {"CLAUDE_CONFIG_DIR": str(tmp_path)})
        file_lock.release_lock(held)
    assert not starts


def _refresh_with_outputs(monkeypatch: pytest.MonkeyPatch, *outputs: str) -> tuple[list[list[str]], list[typing.Any]]:
    remaining = iter(outputs)
    starts: list[list[str]] = []
    clock = [0.0]
    monkeypatch.setattr(claude_usage_refresh.time, "monotonic", lambda: clock[0])

    def run(argv, timeout, **_kwargs):
        if "auth" in argv:
            return SimpleNamespace(returncode=0, stdout='{"email":"same@example.test","subscriptionType":"pro"}')
        starts.append(argv)
        clock[0] += 10
        assert clock[0] - 10 + timeout == 30
        return SimpleNamespace(returncode=0, stdout=next(remaining))

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    return starts, claude_usage_refresh.refresh_claude(Connection("subscription"), {})


def test_model_limit_stays_one_window_across_both_report_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    limit = {"kind": "weekly_scoped", "percent": 10, "scope": {"model": {"display_name": "Fable"}, "surface": None}}
    usage_settings.record_metadata("claude", {"contract": "pro"})
    response = {**limit, "percent": 12, "scope_key": "fable"}
    response["scope"] = {"model": {"id": None, "display_name": "Fable"}, "surface": None}
    _starts, windows = _refresh_with_outputs(monkeypatch, claude_usage.usage_output({"limits": [response]}))
    (reported,) = usage_refresh.record_claude_report({"rate_limits": {"limits": [limit]}})
    assert [(window.window_id, window.scope, window.account) for window in windows] == [
        (reported.window_id, reported.scope, reported.account)
    ]


def test_claude_code_without_the_usage_request_falls_back_to_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    report = {"message": {"usage_report": {"rate_limits": {"limits": [{"kind": "weekly_all", "percent": 7}]}}}}
    starts, windows = _refresh_with_outputs(monkeypatch, claude_usage.UNSUPPORTED_OUTPUT, json.dumps(report))
    assert [window.used_percent for window in windows] == [7]
    assert [argv[-1] for argv in starts] == ["stream-json", "/usage"]


@pytest.mark.parametrize("output", [claude_usage.usage_output(None), ""])
def test_claude_response_without_limits_is_a_failure(monkeypatch: pytest.MonkeyPatch, output: str) -> None:
    with pytest.raises(ValueError, match="利用枠を取得できない"):
        _refresh_with_outputs(monkeypatch, output)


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
            content = json.dumps(data)
        else:
            limit = {"kind": "weekly_all", "percent": 1, "resets_at": reset.isoformat()}
            content = claude_usage.usage_output({"limits": [limit]})
        return SimpleNamespace(returncode=0, stdout=content)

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


@pytest.mark.parametrize("field", ["orgId", "organization"])
def test_claude_account_key_ignores_the_config_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    auth = {"email": "same@example.test", field: "test", "subscriptionType": "pro"}

    def run(argv, **_kwargs):
        if "auth" in argv:
            return SimpleNamespace(returncode=0, stdout=json.dumps(auth))
        return SimpleNamespace(returncode=0, stdout=claude_usage.usage_output({"limits": []}))

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    profiles = []
    for name in ("first", "second"):
        claude_usage_refresh.refresh_claude(Connection("subscription"), {"CLAUDE_CONFIG_DIR": str(tmp_path / name)})
        profiles.append(usage_settings.read_metadata("claude"))
    assert profiles[0]["account"] != profiles[1]["account"]
    assert profiles[0]["account_key"] == profiles[1]["account_key"]
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    login = {"emailAddress": auth["email"], "organizationUuid": "test"}
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": login}), encoding="utf-8")
    assert claude_usage_refresh.same_login(profiles[0])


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
    )
    rival_stopped = threading.Event()
    first_update = threading.Lock()
    reads = threading.local()
    read = usage_settings.read_settings
    acquire_lock = usage_settings.acquire_lock

    def paired_read() -> dict:
        state = read()
        reads.count = getattr(reads, "count", 0) + 1
        if reads.count == 2:
            if first_update.acquire(blocking=False):
                rival_stopped.wait()
            else:
                rival_stopped.set()
        return state

    def observe_contention(handle: typing.IO[str]) -> None:
        try:
            acquire_lock(handle, blocking=False)
        except OSError:
            rival_stopped.set()
            acquire_lock(handle)

    monkeypatch.setattr(usage_settings, "read_settings", paired_read)
    monkeypatch.setattr(usage_settings, "acquire_lock", observe_contention)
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


@pytest.mark.parametrize(
    ("failure", "timed_out"),
    [
        (subprocess.TimeoutExpired("agy", 15), True),
        (process_tree.ReclaimError(["残った子"], [], context="試験"), True),
        (ValueError("synthetic failure"), False),
    ],
)
def test_antigravity_failure_is_recorded_and_does_not_stop_the_claude_refresh(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, timed_out: bool
) -> None:
    fetched: list[str] = []

    def run(*_args, **_kwargs):
        fetched.append("agy")
        raise failure

    async def codex(_read) -> None:
        fetched.append("codex")

    monkeypatch.setattr(antigravity_usage.shutil, "which", lambda _name: "agy")
    monkeypatch.setattr(antigravity_usage.process_tree, "run_with_timeout", run)
    monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", codex)
    monkeypatch.setattr(usage_refresh.claude_connection, "observation_connection", lambda: Connection("subscription"))
    monkeypatch.setattr(claude_usage_refresh, "refresh_claude", lambda *_args, **_kwargs: fetched.append("claude"))
    state = usage_refresh.refresh_for_display()
    assert fetched == ["codex", "agy", "claude"]
    assert state["last_refresh_at"] == 100 and state["refresh_timed_out"] is timed_out
    (recorded,) = state["refresh_failures"]
    assert recorded.startswith(f"agy: {type(failure).__name__}")
    usage_refresh.refresh_for_display()
    assert fetched == ["codex", "agy", "claude"], "取得を待っていた呼び出しは、失敗の記録を使う"

    usage_refresh.record_antigravity_failure(None)
    with pytest.raises(type(failure)):
        antigravity_usage.read_antigravity_usage()
    assert usage_settings.read_settings()["refresh_failures"] == [recorded]


@pytest.mark.parametrize(
    ("stderr", "kind"),
    [("Error: authentication required. Run 'agy' to log in.", "sign_in"), ("Error: backend unavailable", "other")],
)
def test_only_a_lost_antigravity_sign_in_is_reported_as_one(monkeypatch: pytest.MonkeyPatch, stderr: str, kind: str) -> None:
    # 標準出力は、ログインが切れた時も時間切れの時も同じ文になる。 pyfltr: allow-comment(外部制約)
    output = '{"status":"ERROR","error":"authentication failed or timed out"}'
    monkeypatch.setattr(antigravity_usage.shutil, "which", lambda _name: "agy")
    monkeypatch.setattr(
        antigravity_usage.process_tree,
        "run_with_timeout",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout=output, stderr=stderr),
    )
    with pytest.raises(ValueError, match="Antigravity"):
        antigravity_usage.read_antigravity_usage()
    (failure,) = usage_failures.received(usage_settings.read_settings())
    assert (failure["engine"], failure["kind"]) == ("agy", kind)


def _failure(engine: str) -> usage_failures.Failure:
    return usage_failures.from_error(engine, ValueError("失敗"))


def test_only_a_lost_codex_sign_in_is_reported_as_one(monkeypatch: pytest.MonkeyPatch) -> None:
    # 応答は、codex-cli 0.180.0に偽の認証と401・500を返すサーバーを渡して得た（2026-12-28）。 pyfltr: allow-comment(外部制約)
    account = {"account": None, "requiresOpenaiAuth": True}
    signed_in = {"account": {"type": "chatgpt"}}
    limits = "failed to fetch codex rate limits: GET https://example.test/wham/usage failed: "
    cases = (
        ([account], "sign_in"),
        ([ValueError("Your access token could not be refreshed. Please log out and sign in again.")], "sign_in"),
        ([signed_in, ValueError(limits + "401 Unauthorized; content-type=application/json; body={}")], "sign_in"),
        ([signed_in, ValueError(limits + "500 Internal Server Error; content-type=text/plain; body=")], "other"),
        ([ValueError("workspace routing discovery failed")], "other"),
    )
    monkeypatch.setattr(usage_refresh.claude_connection, "observation_connection", lambda: Connection("subscription"))
    monkeypatch.setattr(claude_usage_refresh, "refresh_claude", lambda *_args, **_kwargs: [])
    for answers, kind in cases:
        remaining = iter(answers)

        async def request(_method: str, _params: object, remaining=remaining) -> dict[str, typing.Any]:
            answer = next(remaining)
            if isinstance(answer, ValueError):
                raise answer
            return answer

        async def app_server(read, request=request) -> None:
            await read(request)

        monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", app_server)
        (failure,) = usage_refresh.refresh(quiet=True, antigravity=False).failures
        assert (failure["engine"], failure["kind"]) == ("codex", kind), answers


@pytest.mark.parametrize("antigravity", [False, True])
@pytest.mark.parametrize(("failures", "fetches"), [([], 1), ([_failure("claude")], 3)])
def test_an_antigravity_failure_does_not_refetch_the_other_products(
    monkeypatch: pytest.MonkeyPatch, failures: list[usage_failures.Failure], fetches: int, antigravity: bool
) -> None:
    clock = [100.0]
    calls = []
    monkeypatch.setattr(usage_refresh.time, "time", lambda: clock[0])

    def refresh(**kwargs):
        calls.append(kwargs)
        return usage_refresh.RefreshResult([*failures, *([agy] if antigravity else [])])

    monkeypatch.setattr(usage_refresh, "refresh", refresh)
    agy = _failure("agy")
    usage_refresh.record_antigravity_failure(ValueError("失敗"))
    for _ in range(3):
        state = usage_refresh.refresh_for_display(antigravity=antigravity)
        assert usage_failures.received(state) == [*failures, agy]
        clock[0] += 2
    assert len(calls) == fetches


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


def test_skipped_retry_is_logged_once_per_failure(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    clock = [1000.0]
    monkeypatch.setattr(launch_refresh.time, "monotonic", lambda: clock[0])
    caplog.set_level("INFO", logger="agent-toolkit.usage")

    def failing() -> None:
        raise OSError("接続できない")

    async def failing_async() -> None:
        failing()

    for expected in (1, 2):
        for _ in range(5):
            assert launch_refresh.refresh_for_launch("claude", failing) is False
            assert asyncio.run(launch_refresh.refresh_for_launch_async("claude", failing_async)) is False
        assert caplog.text.count("Claudeの利用枠を取り直せない") == expected
        assert caplog.text.count("失敗したため取り直さず") == expected
        clock[0] += launch_refresh.LAUNCH_RETRY_SECONDS


def test_launch_refresh_failure_does_not_hold_back_display_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    refreshed: list[bool] = []

    def failing() -> None:
        raise OSError("接続できない")

    for product in ("claude", "codex", "agy"):
        launch_refresh.refresh_for_launch(product, failing)
    monkeypatch.setattr(
        usage_refresh, "refresh", lambda **kwargs: refreshed.append(kwargs["force"]) or usage_refresh.RefreshResult([])
    )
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
        results = [owner.result(), *(future.result() for future in joined)]
    assert calls == ["fetch"], "同時の取り直しは取得を1回に合流する"
    assert results == [True] * 4


def test_fable_limited_right_is_reobserved_inside_the_shared_weekly_window(monkeypatch: pytest.MonkeyPatch) -> None:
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


@pytest.mark.asyncio
async def test_codex_contract_falls_back_when_the_account_has_no_plan() -> None:
    async def request(method, _params):
        if method == "account/read":
            return {
                "account": {"email": "user@example.test", "type": "chatgpt", "planType": None},
                "workspaceRouting": {"chatgptAccountId": "workspace"},
            }
        return {"accountId": "workspace", "rateLimits": {"planType": "pro"}}

    await usage_refresh.read_codex_usage(request)
    assert usage_settings.read_metadata("codex")["contract"] == "pro"
