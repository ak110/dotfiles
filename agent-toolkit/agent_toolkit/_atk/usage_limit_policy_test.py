import json
import pathlib

import pytest

from agent_toolkit._atk import config, usage_limit_policy
from agent_toolkit._common import usage_allocation, usage_settings
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.config_support import _main

_KINDS = ("five_hour", "seven_day", None)


@pytest.mark.parametrize(
    "policy,expected",
    [("never", (False, False, False)), ("five-hour", (True, False, False)), ("always", (True, True, True))],
)
def test_decided_usage_wait_policy(monkeypatch: pytest.MonkeyPatch, policy, expected):
    engine = "codex"
    limit_policies.use(monkeypatch, engine, wait=policy)
    assert tuple(usage_limit_policy.should_wait(engine, kind) for kind in _KINDS) == expected
    assert usage_limit_policy.should_wait("claude", "seven_day")


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_retired_wait_settings_do_not_change_the_initial_policy(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], engine
):
    usage_settings.record_metadata("claude", {"account": "host-a", "contract": "max", "account_key": "key-a"})
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    key = f"{engine}_usage_limit_wait"
    row = "claude:key-a" if engine == "claude" else "codex:codex-a"
    path = tmp_path / "config" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({key: "never", "account_settings": json.dumps({row: {key: "always"}})}), encoding="utf-8")
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", "always")
    assert tuple(usage_limit_policy.should_wait(engine, kind) for kind in _KINDS) == (True, engine == "claude", False)
    assert config.limit_policy(engine).wait == ("always" if engine == "claude" else "five-hour")
    before = path.read_bytes()
    assert _main(tmp_path, "config", "set", "--account", "current", key, "always") == 2
    assert _main(tmp_path, "config", "temporary", "set", key, "always") == 2
    capsys.readouterr()
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("engine", "wait", "continue_with", "five_hour", "weekly"),
    [
        ("claude", None, None, ("connection", "wait"), ("connection", "wait")),
        ("claude", "always", None, ("wait",), ("wait",)),
        ("claude", "five-hour", None, ("wait",), ("connection", "candidate", "wait")),
        ("claude", "never", None, ("connection", "candidate", "wait"), ("connection", "candidate", "wait")),
        ("claude", "never", "candidate", ("candidate", "connection", "wait"), ("candidate", "connection", "wait")),
        ("codex", "always", None, ("wait",), ("wait",)),
        ("codex", "five-hour", None, ("wait",), ("candidate", "connection")),
        ("codex", "never", "connection", ("connection", "candidate"), ("connection", "candidate")),
    ],
)
def test_routes_follow_the_decision(monkeypatch: pytest.MonkeyPatch, engine, wait, continue_with, five_hour, weekly) -> None:
    if wait is not None:
        limit_policies.use(monkeypatch, engine, wait=wait, continue_with=continue_with)
    assert usage_limit_policy.routes(engine, "five_hour") == five_hour
    assert usage_limit_policy.routes(engine, "seven_day") == weekly


def test_continuation_is_saved_only_when_decided() -> None:
    policy = usage_allocation.LimitPolicy(engine="claude", wait="never")
    assert "continue_with" not in policy.model_dump_json(), "この欄を知らない旧世代も読めるようにする"
    with pytest.raises(ValueError, match="continue_with"):
        usage_allocation.LimitPolicy(engine="claude", wait="always", continue_with="candidate")


def test_claude_wait_is_limited_to_known_windows():
    assert all(
        usage_limit_policy.should_wait("claude", kind)
        for kind in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet")
    )
    assert not any(usage_limit_policy.should_wait("claude", kind) for kind in ("overage", "other", None))
