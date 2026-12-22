"""同じ従量課金アカウント名の端末が、週予算を1つの値として持つことを、2つの端末の設定で検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json

import pytest

from agent_toolkit._atk import config, config_approvals, config_screen, config_settings, usage_materials
from agent_toolkit._atk.config_sharing_test import _hosts  # noqa: F401
from agent_toolkit._common import payg_budget
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main

__all__ = ["_isolate_platformdirs"]


def _get(hosts, capsys, key: str) -> str:
    capsys.readouterr()
    assert _main(hosts.tmp_path, "config", "get", key) == 0
    return capsys.readouterr().out.strip()


@pytest.mark.parametrize("engine", payg_budget.ENGINES)
def test_saving_on_one_host_reaches_hosts_with_the_same_account_name(hosts, capsys, engine: str) -> None:
    key, account = payg_budget.budget_setting_key(engine), payg_budget.account_setting_key(engine)
    before = {
        "a": {account: "team", key: "unlimited"},
        "b": {account: "team", key: "1600"},
    }
    for name, values in before.items():
        hosts.write_local(name, values)
    for name, expected in (("a", "unlimited"), ("b", "1600")):
        hosts.use(name)
        assert _get(hosts, capsys, key) == expected
        item = config_screen.settings_snapshot(hosts.tmp_path)["settings"][key]
        assert item.get("account_row") == {"key": f"{engine}-payg:team", "saved": False}
        assert (item["saved"], item["source"]) == (expected, "保存値")

    hosts.use("a")
    assert _main(hosts.tmp_path, "config", "set", key, "50") == 0
    for name in before:
        hosts.use(name)
        assert _get(hosts, capsys, key) == "50"
        item = config_screen.settings_snapshot(hosts.tmp_path)["settings"][key]
        assert item.get("account_row") == {"key": f"{engine}-payg:team", "saved": True}
        assert (item["saved"], item["source"]) == ("50", "アカウントの設定")
        assert hosts.local(name) == before[name]

    # 既定値へ戻しても、端末に残る古い値へは戻らない。  # pyfltr: allow-comment
    assert _main(hosts.tmp_path, "config", "set", key, "--clear") == 0
    for name in before:
        hosts.use(name)
        assert _get(hosts, capsys, key) == "0"


def test_other_accounts_and_unnamed_hosts_keep_their_values(hosts, capsys) -> None:
    key = "claude_payg_weekly_budget_usd"
    hosts.write_local("a", {"claude_payg_account": "team", key: "10"})
    hosts.use("a")
    config_screen.update_settings({"action": "set", "key": key, "value": "50", "confirm_saved": True})
    for local, expected in (
        ({key: "30"}, "30"),
        ({"claude_payg_account": "other", key: "20"}, "20"),
        ({"codex_payg_account": "team", "codex_payg_weekly_budget_usd": "7"}, "0"),
    ):
        hosts.write_local("b", local)
        hosts.use("b")
        assert _get(hosts, capsys, key) == expected
    assert _get(hosts, capsys, "codex_payg_weekly_budget_usd") == "7"


def test_environment_and_temporary_values_override_the_account_value(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "claude_payg_weekly_budget_usd"
    hosts.write_local("a", {"claude_payg_account": "team"})
    hosts.use("a")
    config.save_mutable_settings({key: "50"})
    config_screen.update_settings({"action": "temporary", "key": key, "value": "80"})
    assert config.resolve_mutable_setting(key) == "80"
    monkeypatch.setenv(config_settings.config_env_name(key), "90")
    assert config.resolve_mutable_setting(key) == "90"
    assert config_screen.saved_setting_value(key) == "50"


def test_name_saved_together_decides_the_row(hosts) -> None:
    key = "claude_payg_weekly_budget_usd"
    hosts.use("a")
    assert config.save_mutable_settings({key: "50", "claude_payg_account": " team "})
    assert hosts.local("a") == {"claude_payg_account": "team"}
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {"claude-payg:team": {key: "50"}}
    assert not config.save_mutable_settings({key: "50"})


def test_budget_judgment_reads_the_account_value(hosts) -> None:
    hosts.write_local("a", {"claude_payg_account": "team", "claude_payg_weekly_budget_usd": "5"})
    hosts.use("a")
    config.save_mutable_settings({"claude_payg_weekly_budget_usd": "50"})
    assert config.payg_budget_status("claude", include_peers=False).budget_usd == 50
    sources = usage_materials.setting_sources()
    assert config.resolve_mutable_setting("claude_payg_weekly_budget_usd", local=sources, shared={}) == "50"
    assert "account_settings" in config_approvals.PROTECTED_POLICY_KEYS


@pytest.mark.parametrize(
    ("row", "values"),
    [
        ("claude-payg:", {"claude_payg_weekly_budget_usd": "1"}),
        ("claude-payg: team", {"claude_payg_weekly_budget_usd": "1"}),
        ("claude-payg:team", {"codex_payg_weekly_budget_usd": "1"}),
        ("claude-payg:team", {"claude_payg_weekly_budget_usd": "-1"}),
        ("claude-payg:team", {"claude_payg_weekly_budget_usd": 1}),
    ],
)
def test_invalid_rows_are_rejected(row: str, values: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        config_settings.parse_account_settings(json.dumps({row: values}))


def test_names_that_look_like_unobserved_accounts_are_accepted() -> None:
    table = {"claude-payg:local: 開発": {"claude_payg_weekly_budget_usd": "1"}}
    assert config_settings.parse_account_settings(json.dumps(table)) == table
