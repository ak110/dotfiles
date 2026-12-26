import json
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._atk import (
    config,
    config_resolution,
    config_usage,
    usage_refresh,
)
from agent_toolkit._common import (
    usage_settings,
)
from agent_toolkit._testing.config_support import (
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
)

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


@pytest.fixture(autouse=True)
def isolated_usage(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_usage.time, "time", lambda: 100.0)
    monkeypatch.setattr(usage_refresh, "ensure_fresh", lambda **_kwargs: None)


def test_temporary_terminal_summary_preserves_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", "false") == 0
    shown = capsys.readouterr().out
    assert "明示解除まで" in shown and "claude_code_mode: false（適用期間内）" in shown
    assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
    assert json.loads(capsys.readouterr().out)["effective"] == {"claude_code_mode": "false"}
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    assert "一時指定はない" in capsys.readouterr().out


def test_temporary_reports_changed_deadline_for_other_active_keys(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    command = ("config", "temporary", "set")
    old, new = "2098-05-01T12:00:00+09:00", "2099-06-01T12:00:00+09:00"
    assert _main(tmp_path, *command, "claude_payg_weekly_budget_usd", "unlimited", "--until", old) == 0
    assert "期限を変更" not in capsys.readouterr().out
    assert _main(tmp_path, *command, "claude_code_mode", "false", "--until", new) == 0
    shown = capsys.readouterr().out
    assert f"{old} → {new}" in shown and "対象: claude_payg_weekly_budget_usd" in shown
    assert _main(tmp_path, *command, "claude_code_mode", "true", "--until", new) == 0
    assert "期限を変更" not in capsys.readouterr().out
    assert _main(tmp_path, *command, "claude_code_mode", "false") == 0
    shown = capsys.readouterr().out
    assert f"{new} → 明示解除まで" in shown and "対象: claude_payg_weekly_budget_usd" in shown


@pytest.mark.parametrize(
    ("argv", "guidance"),
    [
        (("set", "claude_code_mode", "review"), "temporary set claude_code_mode <VALUE>"),
        (("set", "claude_code_mode", "false", "--until", "2099-01-01T12:00"), "--until 2030-01-01T12:00:00+09:00"),
        (("set", "serve_port", "3000"), "temporary set --help"),
        (("clear", "serve_port"), "temporary set --help"),
    ],
)
def test_temporary_invalid_input_guides_temporary_operation(tmp_path, capsys, argv, guidance):
    assert _main(tmp_path, "config", "temporary", *argv) == 2
    shown = capsys.readouterr()
    assert guidance in shown.err
    assert "atk config set" not in shown.err


def test_temporary_expiry_uses_current_normal_setting(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "claude_payg_weekly_budget_usd"
    first, temporary, latest = "10", "20", "30"
    assert _main(tmp_path, "config", "set", key, first) == 0
    assert _main(tmp_path, "config", "temporary", "set", key, temporary, "--until", "1970-01-01T00:03:20+00:00") == 0
    assert config.resolve_mutable_setting(key) == temporary
    assert _main(tmp_path, "config", "set", key, latest) != 0
    assert config.resolve_mutable_setting(key) == temporary
    state = usage_settings.read_settings()
    assert config_usage._temporary_view(state, active_only=True)["values"] == {key: temporary}
    for now in (200.0, 201.0):
        monkeypatch.setattr(config_usage.time, "time", lambda now=now: now)
        assert config.resolve_mutable_setting(key) == latest
        shown = config_usage._temporary_view(state, active_only=True)
        assert shown["values"] is None and shown["until"] is None
        assert config_usage._temporary_view(state)["values"] == {key: temporary}


def test_environment_wins_and_clear_does_not_restore_snapshot(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "claude_payg_weekly_budget_usd"
    assert _main(tmp_path, "config", "set", key, "10") == 0
    assert _main(tmp_path, "config", "temporary", "set", key, "20") == 0
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "40")
    assert config.resolve_mutable_setting(key) == "40"
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD")
    assert config.resolve_mutable_setting(key) == "10"


@pytest.mark.parametrize(
    "key,value,extra",
    [
        ("execute_model", "codex:model/low", ["--until", "2030-01-01T09:00:00"]),
        ("claude_payg_env_file", "/not/allowed", []),
    ],
)
def test_invalid_temporary_input_does_not_save(tmp_path: pathlib.Path, key: str, value: str, extra: list[str]) -> None:
    assert _main(tmp_path, "config", "temporary", "set", key, value, *extra) == 2
    assert not config_usage.temporary_settings()


def test_set_with_temporary_value_requires_no_resave_after_clearing_one_key(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(tmp_path, "config", "temporary", "set", "claude_payg_weekly_budget_usd", "20") == 0
    assert _main(tmp_path, "config", "temporary", "set", "codex_payg_weekly_budget_usd", "30") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "set", "claude_payg_weekly_budget_usd", "10") != 0
    output = capsys.readouterr()
    assert "成功:" not in output.out
    assert "保存済み" in output.err and "temporary clear claude_payg_weekly_budget_usd" in output.err
    assert _main(tmp_path, "config", "temporary", "clear", "claude_payg_weekly_budget_usd") == 0
    assert config.resolve_mutable_setting("claude_payg_weekly_budget_usd") == "10"
    assert config.resolve_mutable_setting("codex_payg_weekly_budget_usd") == "30"


def test_old_host_temporary_values_never_reactivate(tmp_path, capsys):
    allowed = {
        "claude_code_mode": "false",
        "claude_payg_weekly_budget_usd": "0",
        "codex_payg_weekly_budget_usd": "1",
        "gemini_payg_weekly_budget_usd": "2",
    }
    retired = {
        **dict.fromkeys(
            (
                "orchestrate_model",
                "execute_model",
                "review_model",
                "review_fast_model",
                "chores_model",
                "chores_fast_model",
                "write_model",
            ),
            "claude:opus/high",
        ),
        "codex_fast_mode": "true",
        "claude_usage_limit_wait": "never",
        "codex_usage_limit_wait": "never",
    }
    path = usage_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        path.write_text(json.dumps({"values": allowed | retired}), encoding="utf-8")
        assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown["effective"] == shown["temporary"]["values"] == allowed
        assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", "true") == 0
        assert json.loads(capsys.readouterr().out)["effective"] == allowed | {"claude_code_mode": "true"}


def test_claude_reserve_temporary_setting_is_limited_to_the_observed_account(tmp_path, monkeypatch, capsys):
    key = "claude_weekly_reserve"
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    args = ("config", "temporary", "set", key, "off")
    assert _main(tmp_path, *args) == 2
    until = "1970-01-01T00:03:20+00:00"
    assert _main(tmp_path, *args, "--until", until) == 0
    assert config_resolution.claude_weekly_guard_enabled() is False
    assert _main(tmp_path, "config", "usage") == 0
    assert f"尽きる見込みの保護=無効（一時指定、{until}まで）" in capsys.readouterr().out
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
    assert json.loads(capsys.readouterr().out)["effective"][key] == "off"
    assert _main(tmp_path, "config", "usage", "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["metadata"]["claude"]["account"] == "one"
    assert report["allocation"]["limits"]
    assert report["claude_weekly_quota_guard"]["enabled"] is False
    usage_settings.record_metadata("claude", {"account": "two", "contract": "max"})
    assert config_resolution.claude_weekly_guard_enabled() is True
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    monkeypatch.setattr(time, "time", lambda: 200.0)
    assert config_resolution.claude_weekly_guard_enabled() is True


_RESERVE = "claude_weekly_reserve"
_RESERVE_UNTIL = "2098-06-01T12:00:00+09:00"
_BUDGET = "codex_payg_weekly_budget_usd"


def _shown_temporary(tmp_path, capsys) -> dict[str, Any]:
    capsys.readouterr()
    assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "other",
    [None, (_RESERVE_UNTIL,), ("2099-06-01T12:00:00+09:00",), ("2097-06-01T12:00:00+09:00",), (None,)],
    ids=["no-other", "same", "later", "earlier", "unlimited"],
)
def test_claude_reserve_release_keeps_other_temporary_settings(tmp_path, capsys, other):
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    if other is not None:
        config_usage.update_temporary(_BUDGET, "5", other[0])
    values = {} if other is None else {_BUDGET: "5"}
    until = None if other is None else other[0]
    release = ("config", "temporary", "set", _RESERVE, "off", "--until", _RESERVE_UNTIL)

    assert _main(tmp_path, *release) == 0

    released = {"values": values | {_RESERVE: "off"}, "until": until, "claude_weekly_reserve_until": _RESERVE_UNTIL}
    assert _shown_temporary(tmp_path, capsys) == {"temporary": released, "effective": released["values"]}
    assert config_resolution.claude_weekly_guard_enabled() is False
    assert f"尽きる見込みの保護=無効（一時指定、{_RESERVE_UNTIL}まで）" in config_usage.limit_policy_line("claude")

    changed = "2096-01-01T00:00:00+09:00"
    assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", "false", "--until", changed) == 0
    later = {
        "values": released["values"] | {"claude_code_mode": "false"},
        "until": changed,
        "claude_weekly_reserve_until": _RESERVE_UNTIL,
    }
    assert _shown_temporary(tmp_path, capsys)["temporary"] == later
    assert _RESERVE not in usage_settings.read_settings()["values"]
    config_usage.update_temporary("claude_code_mode", None, None)
    if other is not None:
        config_usage.update_temporary(_BUDGET, "5", until)

    assert _main(tmp_path, "config", "temporary", "clear", _RESERVE) == 0

    restored = {"values": values or None, "until": until, "claude_weekly_reserve_until": None}
    assert _shown_temporary(tmp_path, capsys) == {"temporary": restored, "effective": values}
    assert usage_settings.claude_reserve_release(usage_settings.read_settings()) is None
    assert config_resolution.claude_weekly_guard_enabled() is True


def test_past_deadline_is_rejected_and_keeps_other_temporary_settings(tmp_path, capsys):
    config_usage.update_temporary(_BUDGET, "5", None)
    past = "1970-01-01T00:00:50+00:00"
    assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", "false", "--until", past) == 2
    assert "期限が過ぎている" in capsys.readouterr().err
    assert _shown_temporary(tmp_path, capsys)["effective"] == {_BUDGET: "5"}


def test_claude_reserve_and_other_deadlines_expire_separately(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    first, second = "1970-01-01T00:03:20+00:00", "1970-01-01T00:05:00+00:00"
    config_usage.update_temporary(_BUDGET, "5", first)
    config_usage.update_temporary(_RESERVE, "off", second)
    monkeypatch.setattr(time, "time", lambda: 250.0)
    assert usage_settings.temporary_settings() == {_RESERVE: "off"}
    assert _main(tmp_path, "config", "temporary", "show") == 0
    shown = capsys.readouterr().out.splitlines()
    assert shown == [
        f"一時指定の期限: {first}",
        f"{_BUDGET}: 5（期限切れ）",
        f"{_RESERVE}: off（適用期間内。期限は単独で {second}）",
    ]
    usage_settings.record_metadata("claude", {"account": "two", "contract": "max"})
    assert _main(tmp_path, "config", "temporary", "show") == 0
    assert "アカウントが違うため適用外" in capsys.readouterr().out
    monkeypatch.setattr(time, "time", lambda: 300.0)
    assert _main(tmp_path, "config", "temporary", "show") == 0
    assert f"{_RESERVE}: off（期限切れ。" in capsys.readouterr().out


def test_release_saved_with_a_shared_deadline_stays_until_that_deadline(tmp_path, capsys):
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    state = usage_settings.read_settings()
    state.update(values={_RESERVE: "off", _BUDGET: "5"}, until=_RESERVE_UNTIL, reserve_account="one")
    usage_settings.settings_path().write_text(json.dumps(state), encoding="utf-8")
    assert config_resolution.claude_weekly_guard_enabled() is False

    assert _main(tmp_path, "config", "temporary", "set", _BUDGET, "6") == 0

    assert _shown_temporary(tmp_path, capsys)["temporary"] == {
        "values": {_RESERVE: "off", _BUDGET: "6"},
        "until": None,
        "claude_weekly_reserve_until": _RESERVE_UNTIL,
    }
    assert config_resolution.claude_weekly_guard_enabled() is False


def test_release_ends_when_a_shared_deadline_version_clears_it(tmp_path, capsys):
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    config_usage.update_temporary(_RESERVE, "off", _RESERVE_UNTIL)
    state = usage_settings.read_settings()
    for name in ("values", "until", "reserve_account"):
        state.pop(name, None)
    usage_settings.settings_path().write_text(json.dumps(state), encoding="utf-8")

    assert config_resolution.claude_weekly_guard_enabled() is True
    assert _shown_temporary(tmp_path, capsys)["temporary"]["claude_weekly_reserve_until"] is None


def test_clear_all_recovers_from_unreadable_temporary_values(tmp_path, capsys):
    path = usage_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"values": {_BUDGET: 5}}), encoding="utf-8")
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    assert _shown_temporary(tmp_path, capsys)["effective"] == {}
