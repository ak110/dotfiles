import json
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit._atk import claude_connection as connection
from agent_toolkit._atk import config, config_env, orchestrator
from agent_toolkit._common import claude_connection as settings
from agent_toolkit._common import payg_budget
from agent_toolkit._testing import fixed_responses
from agent_toolkit._testing.config_support import observe_stopping_subscriptions


@pytest.fixture(autouse=True)
def _observe_accounts() -> None:
    observe_stopping_subscriptions()


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    *,
    credits_env: str = "",
    payg_env: str = "",
    payg_budget: str = "0",
    subscription: bool = True,
) -> None:
    updates: dict[str, str] = {"claude_payg_weekly_budget_usd": payg_budget}
    if credits_env:
        updates["claude_credits_env"] = credits_env
    if payg_env:
        updates["claude_payg_env"] = payg_env
    config.save_mutable_settings(updates)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription" if subscription else "")


@pytest.mark.parametrize("role", ["orchestrator", "delegate"])
@pytest.mark.parametrize(
    ("available", "orchestrator_expected", "delegate_expected"),
    [
        ({"subscription"}, ["subscription"], ["subscription"]),
        ({"credits"}, [], ["credits"]),
        ({"payg"}, ["payg"], ["payg"]),
        ({"subscription", "credits"}, ["subscription"], ["credits", "subscription"]),
        ({"subscription", "payg"}, ["payg", "subscription"], ["subscription", "payg"]),
        ({"credits", "payg"}, ["payg"], ["credits", "payg"]),
        ({"subscription", "credits", "payg"}, ["payg", "subscription"], ["credits", "subscription", "payg"]),
    ],
)
def test_candidates_skip_unconfigured_kinds(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    available: set[str],
    orchestrator_expected: list[str],
    delegate_expected: list[str],
) -> None:
    _configure(
        monkeypatch,
        credits_env="ANTHROPIC_API_KEY=test-key\n" if "credits" in available else "",
        payg_env="ANTHROPIC_API_KEY=test-key\n" if "payg" in available else "",
        payg_budget="unlimited",
        subscription="subscription" in available,
    )
    if available == {"subscription"}:
        config.save_mutable_settings(
            {"claude_payg_env": "ANTHROPIC_API_KEY=unused-payg\n", "claude_payg_weekly_budget_usd": "0"}
        )
    choices = connection.candidates(role)
    expected = orchestrator_expected if role == "orchestrator" else delegate_expected
    assert [item.kind for item in choices.connections] == expected
    assert not choices.warnings
    for item in choices.connections:
        if item.kind in {"credits", "payg"}:
            assert connection.connection_overrides(item)["ANTHROPIC_API_KEY"] == "test-key"


@pytest.mark.parametrize("role", ["orchestrator", "delegate"])
def test_payg_is_used_only_when_budget_allows(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    _configure(monkeypatch, payg_env="ANTHROPIC_API_KEY=test-key\n", payg_budget="0", subscription=False)
    choices = connection.candidates(role)
    assert not choices.connections
    with pytest.raises(ValueError, match="Claude接続候補がありません"):
        choices.require_first()
    with pytest.raises(ValueError, match="claude_payg_weekly_budget_usd"):
        choices.require_first()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"used_usd": 1.0, "allowed": True}, ""),
        ({"used_usd": 1.0, "allowed": False, "shared_unresolved": True}, "共有する端末"),
        ({"used_usd": 20.0, "allowed": False}, "上限($20.00)に達している"),
        ({"used_usd": 15.0, "reserved_usd": 5.0, "allowed": False}, "上限($20.00)に達している"),
    ],
)
def test_payg_exclusion_names_the_budget_only_when_it_is_spent(
    monkeypatch: pytest.MonkeyPatch, status: dict[str, Any], expected: str
) -> None:
    _configure(monkeypatch, payg_env="ANTHROPIC_API_KEY=test-key\n", payg_budget="20")
    budget = payg_budget.PaygBudgetStatus("claude", "20", 20.0, False, week_start=payg_budget.week_start_jst(), **status)
    monkeypatch.setattr(connection, "payg_budget_status", lambda _engine: budget)
    monkeypatch.setattr(connection, "connection_order", lambda *_args, **_kwargs: ("subscription",))
    text = "".join(connection.candidates("delegate").diagnostics)
    assert expected in text
    assert ("上限" in text) == ("上限" in expected)


def test_cli_sessions_exclude_credits(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, credits_env="ANTHROPIC_API_KEY=test-key\n")
    cli = connection.candidates("orchestrator", cli=True)
    assert [item.kind for item in cli.connections] == ["subscription"]
    assert [item.kind for item in connection.candidates("orchestrator").connections] == ["subscription"]
    run_skill = connection.candidates("orchestrate", cli=True)
    assert [item.kind for item in run_skill.connections] == ["subscription"] and not run_skill.warnings
    assert [item.kind for item in connection.candidates("orchestrate").connections] == ["credits", "subscription"]


def test_unmanaged_environment_inherits(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("CLAUDE_CREDITS_ENV", "CLAUDE_PAYG_ENV"):
        monkeypatch.delenv(f"AGENT_TOOLKIT_CONFIG_{key}", raising=False)
    assert [item.kind for item in connection.candidates("delegate").connections] == ["inherit"]
    assert [item.kind for item in connection.candidates("orchestrator", cli=True).connections] == ["inherit"]


@pytest.mark.parametrize("kind", ["subscription", "credits", "payg"])
@pytest.mark.parametrize("resumed", [False, True])
def test_all_api_files_are_isolated(monkeypatch: pytest.MonkeyPatch, kind: settings.ConnectionKind, resumed: bool) -> None:
    _configure(
        monkeypatch,
        credits_env="ANTHROPIC_API_KEY=credits-key\nCREDITS_ONLY=credits\n",
        payg_env="ANTHROPIC_AUTH_TOKEN=payg-key\nPAYG_ONLY=payg\n",
        payg_budget="unlimited",
    )
    parent = {"CREDITS_ONLY": "parent-credits", "PAYG_ONLY": "parent-payg", "CLAUDE_CODE_OAUTH_TOKEN": "subscription"}
    selected = next(item for item in connection.candidates("delegate", env=parent).connections if item.kind == kind)
    if resumed:
        selected = connection.apply_current_settings(
            connection.Connection(kind, selected.api_env_file, (config_env.reference("claude_credits_env"),)), env=parent
        )
    child = connection.connection_environment(parent, selected)
    merged = json.loads(
        settings.merge_settings(json.dumps({"env": parent}), child, None, isolation_keys=connection.isolation_keys(selected))
    )["env"]
    for environment in (child, merged):
        assert environment.get("CREDITS_ONLY") == ("credits" if kind == "credits" else None)
        assert environment.get("PAYG_ONLY") == ("payg" if kind == "payg" else None)
        assert environment.get("CLAUDE_CODE_OAUTH_TOKEN") == ("subscription" if kind == "subscription" else None)


def test_cli_uses_all_api_isolation_files(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(
        monkeypatch,
        credits_env="ANTHROPIC_API_KEY=credits-key\nCREDITS_ONLY=credits\n",
        payg_env="ANTHROPIC_AUTH_TOKEN=payg-key\nPAYG_ONLY=payg\n",
        payg_budget="0",
    )
    parent = {"CREDITS_ONLY": "parent", "PAYG_ONLY": "parent", "CLAUDE_CODE_OAUTH_TOKEN": "subscription"}
    selected = connection.candidates("cli", env=parent, cli=True).require_first()
    assert selected.kind == "subscription"
    assert connection.connection_environment(parent, selected) == {"CLAUDE_CODE_OAUTH_TOKEN": "subscription"}


@pytest.mark.parametrize("invalid", ["empty-file", "comments-only", "no-auth-key"])
def test_invalid_env_disables_api_candidate(
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    content = {"empty-file": "", "comments-only": "# APIキーは未記入\n\n", "no-auth-key": "AWS_REGION=us-east-1\n"}[invalid]
    _configure(monkeypatch, credits_env=content, payg_env="ANTHROPIC_API_KEY=unused-payg\n", payg_budget="0")
    choices = connection.candidates("delegate")
    assert [item.kind for item in choices.connections] == ["subscription"]
    if invalid in {"empty-file", "comments-only"}:
        assert not choices.warnings
    else:
        assert "claude_credits_env" in choices.warnings[0]
        assert "atk config set" in choices.warnings[0]


@pytest.mark.parametrize(
    ("saved", "budget", "expected"),
    [
        ("subscription", "0", "subscription"),
        ("credits", "0", "credits"),
        ("payg", "unlimited", "payg"),
        ("payg", "0", "credits"),
        ("inherit", "0", "credits"),
    ],
)
def test_saved_connection_moves_only_when_outside_order(
    monkeypatch: pytest.MonkeyPatch, saved: settings.ConnectionKind, budget: str, expected: str
) -> None:
    _configure(
        monkeypatch,
        credits_env="ANTHROPIC_API_KEY=credits-key\n",
        payg_env="ANTHROPIC_API_KEY=payg-key\n",
        payg_budget=budget,
    )
    ref = {"credits": config_env.reference("claude_credits_env"), "payg": config_env.reference("claude_payg_env")}.get(saved)
    resolved = connection.apply_current_settings(connection.Connection(saved, ref), role="delegate")
    assert resolved.kind == expected
    assert connection.outside_order(saved, "delegate") is (saved != expected)


@pytest.mark.parametrize("platform", ["linux", "win32", "darwin"])
def test_subscription_login_without_environment_token(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("CUSTOM_CONNECTION", "parent")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    credentials = tmp_path / ".credentials.json"
    credentials.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "test-login", "refreshToken": "test-refresh"}}), encoding="utf-8"
    )
    calls: list[list[str]] = []

    def status(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path)
        assert "CUSTOM_CONNECTION" not in kwargs["env"]
        assert "CUSTOM_CONNECTION" not in json.loads(argv[argv.index("--settings") + 1])["env"]
        return subprocess.CompletedProcess(argv, 0, json.dumps({"authMethod": "claude.ai", "loggedIn": True}))

    monkeypatch.setattr(subprocess, "run", status)
    assert settings.subscription_available(platform=platform, isolation_keys=settings.AUTH_ENV | {"CUSTOM_CONNECTION"})
    assert bool(calls) is (platform == "darwin")


def test_probe_settings_are_reclaimed_on_interrupt(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    api = tmp_path / "api.env"
    api.write_text("ANTHROPIC_API_KEY=key\nCUSTOM_CONNECTION=selected\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    fixed_responses.connections(monkeypatch, connection.Candidates((connection.Connection("payg", str(api)),)))
    monkeypatch.setattr(orchestrator, "_probe_model", lambda *_args: "model")
    captured: list[pathlib.Path] = []

    def interrupted(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(pathlib.Path(argv[argv.index("--settings") + 1]))
        assert captured[0].is_file()
        assert kwargs["env"]["CUSTOM_CONNECTION"] == "selected"
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        orchestrator.select_available(
            [("claude", "model", "low")],
            {},
            tmp_path,
            orchestrator.ProbeContext("test", "調査"),
        )
    assert captured
    assert not captured[0].exists()
