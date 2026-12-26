import json

import pytest

from agent_toolkit._atk import config_screen, config_settings
from agent_toolkit._atk.config_sharing_test import _hosts  # noqa: F401
from agent_toolkit._common import usage_settings
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.config_support import _main

_KEY = "claude_payg_weekly_budget_usd"


@pytest.mark.parametrize("key", sorted(config_settings.MUTABLE_KEY_DEFAULTS))
def test_snapshot_isolates_bad_setting(tmp_path, key):
    bad = "1,000" if key in config_settings.PAYG_BUDGET_KEYS else "bad\nvalue!"
    config_settings.save_config({key: bad})
    snapshot = config_screen.settings_snapshot(tmp_path)
    settings = snapshot["settings"]
    assert settings.keys() == config_settings.MUTABLE_KEY_DEFAULTS.keys()
    other = "serve_host" if key == "serve_port" else "serve_port"
    assert settings[other]["effective"] == config_settings.MUTABLE_KEY_DEFAULTS[other]
    if key in config_settings.PAYG_BUDGET_KEYS | config_settings.PAYG_ACCOUNT_KEYS or key == "account_settings":
        assert settings[key]["effective"] is None
        assert key in settings[key]["error"]
        assert settings[key]["saved"] == bad
        if key in config_settings.PAYG_BUDGET_KEYS:
            assert key.split("_")[0] not in snapshot["payg_budget"]


def test_snapshot_environment_override(tmp_path, monkeypatch):
    monkeypatch.setenv(config_settings.config_env_name(_KEY), "$100")
    item = config_screen.settings_snapshot(tmp_path)["settings"][_KEY]
    assert item["effective"] is None
    assert config_settings.config_env_name(_KEY) in item["error"]
    config_screen.update_settings({"action": "set", "key": _KEY, "value": "100", "confirm_saved": True})
    assert config_settings.load_config()[_KEY] == "100"


def test_snapshot_temporary_budget(tmp_path):
    usage_settings.settings_path().parent.mkdir(parents=True, exist_ok=True)
    usage_settings.settings_path().write_text(json.dumps({"values": {_KEY: "x"}}), encoding="utf-8")
    snapshot = config_screen.settings_snapshot(tmp_path)
    assert snapshot["settings"][_KEY]["effective"] is None
    assert _KEY in snapshot["settings"][_KEY]["error"]
    assert snapshot["temporary"]["values"] == {_KEY: "x"}
    config_screen.update_settings({"action": "temporary-value", "key": _KEY, "value": "14"})
    assert usage_settings.temporary_settings() == {_KEY: "14"}


def test_shared_account_table_is_repairable_from_remote_snapshot(hosts, capsys):
    hosts.use("a")
    hosts.write_local("a", {"claude_payg_account": "team"})
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "business"})
    path = hosts.notes["a"] / config_settings.SHARED_SETTINGS_FILENAME
    path.write_text(json.dumps({"account_settings": "{", "session_review_auto_start": "false"}), encoding="utf-8")
    git.commit_all(hosts.notes["a"], "broken table")
    assert _main(hosts.tmp_path, "config", "snapshot", "--read-only") == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert snapshot["settings"]["session_review_auto_start"]["effective"] == "false"
    assert snapshot["settings"]["account_settings"]["saved"] == "{"
    assert "JSON" in snapshot["settings"]["account_settings"]["error"]
    assert snapshot["settings"][_KEY]["effective"] is None
    assert not snapshot["usage_display"]["account_settings"]
    config_screen.update_settings(
        {"action": "set", "key": "account_settings", "value": json.dumps({"claude-payg:team": {_KEY: "14"}})}
    )
    hosts.use("b")
    assert config_settings.account_row("claude-payg:team") == {_KEY: "14"}


def test_invalid_reserve_deadline_keeps_the_other_temporary_values(tmp_path):
    state = {"values": {_KEY: "3"}, "reserve_account": "test", usage_settings.CLAUDE_RESERVE_UNTIL: "bad"}
    usage_settings.settings_path().parent.mkdir(parents=True, exist_ok=True)
    usage_settings.settings_path().write_text(json.dumps(state), encoding="utf-8")
    snapshot = config_screen.settings_snapshot(tmp_path)
    assert snapshot["settings"][_KEY]["effective"] == "3"
    assert "bad" in snapshot["temporary"]["errors"][usage_settings.CLAUDE_RESERVE_UNTIL]
    config_screen.update_settings({"action": "temporary-remove", "key": usage_settings.CLAUDE_RESERVE_KEY})
    assert usage_settings.temporary_settings() == {_KEY: "3"}
