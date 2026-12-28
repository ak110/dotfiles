import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Iterator

import pytest

from agent_toolkit._agents_server import api_credits
from agent_toolkit._atk import claude_connection
from agent_toolkit._common import env_values, runtime_environment, usage_observation

_CREDITS = claude_connection.Connection("credits", "credits.env", ("credits.env",))
_SUBSCRIPTION = claude_connection.Connection("subscription", isolation_env_files=("credits.env",))
_PACKAGE_PARENT = pathlib.Path(__file__).parents[2]
_TTL = api_credits.CREDIT_SHORTAGE_TTL_SECONDS


@pytest.fixture(autouse=True)
def _forget_shared_observations() -> Iterator[None]:
    api_credits.clear()
    yield
    api_credits.clear()


def _kind(connection: claude_connection.Connection) -> str:
    return connection.kind


def test_connections_keep_order_without_observation() -> None:
    assert api_credits.order((_CREDITS, _SUBSCRIPTION), _kind, engine="claude", now=0.0) == (_CREDITS, _SUBSCRIPTION)


@pytest.mark.parametrize(("elapsed", "reordered"), [(0.0, True), (_TTL - 1.0, True), (_TTL, False), (_TTL + 1.0, False)])
def test_credits_move_behind_subscription_only_within_ttl(elapsed: float, reordered: bool) -> None:
    api_credits.record_shortage("claude", now=1000.0)
    ordered = api_credits.order((_CREDITS, _SUBSCRIPTION), _kind, engine="claude", now=1000.0 + elapsed)
    assert ordered == ((_SUBSCRIPTION, _CREDITS) if reordered else (_CREDITS, _SUBSCRIPTION))


def test_observation_is_kept_per_engine() -> None:
    api_credits.record_shortage("codex", now=0.0)
    assert api_credits.order((_CREDITS, _SUBSCRIPTION), _kind, engine="claude", now=1.0) == (_CREDITS, _SUBSCRIPTION)
    providers = (("credits", "credit-provider"), ("subscription", "openai"))
    assert api_credits.order(providers, lambda item: item[0], engine="codex", now=1.0) == providers[::-1]


def test_unidentified_claude_setting_is_shown_but_does_not_reorder_other_conversations() -> None:
    api_credits.record_shortage("claude", now=1000.0)
    api_credits.clear()
    assert usage_observation.read_credit_shortage("claude") == 1000.0
    choices = (_CREDITS, _SUBSCRIPTION)
    assert api_credits.order(choices, _kind, engine="claude", now=1001.0) == choices


def test_shortage_seen_by_another_process_reorders_credits(tmp_path: pathlib.Path) -> None:
    reference = _credits_reference(tmp_path / "config.json", "ANTHROPIC_API_KEY=credits-a\n")
    code = (
        "import sys; from agent_toolkit._agents_server import api_credits; "
        "api_credits.record_shortage('claude', source=api_credits.credit_source(sys.argv[1]))"
    )
    subprocess.run([sys.executable, "-c", code, reference], check=True, cwd=_PACKAGE_PARENT)
    credits = claude_connection.Connection("credits", reference, ())
    assert api_credits.order((credits, _SUBSCRIPTION), _kind, engine="claude") == (_SUBSCRIPTION, credits)


def test_unreadable_saved_observation_keeps_order(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_name: str) -> float:
        raise ValueError("broken")

    monkeypatch.setattr(usage_observation, "read_credit_shortage", broken)
    entries = (("credits", "a"), ("subscription", "b"))
    assert api_credits.order(entries, lambda item: item[0], engine="codex") == entries


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Credit balance is too low to access the Anthropic API", True),
        ("{'type': 'billing_error'}", True),
        ("Insufficient credits", True),
        ("Claude usage limit reached", False),
        ("rate_limit_error", False),
    ],
)
def test_credit_shortage_detection_excludes_usage_limits(text: str, expected: bool) -> None:
    assert api_credits.is_credit_shortage(text) is expected


def _caller(tmp_path: pathlib.Path) -> runtime_environment.CallerContext:
    return runtime_environment.CallerContext(dict(os.environ), tmp_path)


def _credits_reference(config: pathlib.Path, value: str) -> str:
    config.write_text(json.dumps({"claude_credits_env": value, "unrelated": "x"}), encoding="utf-8")
    return env_values.reference(config, "claude_credits_env")


@pytest.mark.parametrize(
    ("elapsed", "changed_value", "reordered"), [(0.0, False, True), (_TTL, False, False), (0.0, True, False)]
)
def test_claude_shortage_seen_in_another_conversation_reorders_same_credit_setting(
    tmp_path: pathlib.Path, elapsed: float, changed_value: bool, reordered: bool
) -> None:
    config = tmp_path / "config.json"
    reference = _credits_reference(config, "ANTHROPIC_API_KEY=credits-a\n")
    source = api_credits.credit_source(reference)
    assert source is not None
    assert "credits-a" not in source
    with runtime_environment.bind(_caller(tmp_path)):
        api_credits.record_shortage("claude", now=1000.0, source=source)
    if changed_value:
        _credits_reference(config, "ANTHROPIC_API_KEY=credits-b\n")
    credits = claude_connection.Connection("credits", reference, ())
    with runtime_environment.bind(_caller(tmp_path)):
        ordered = api_credits.order((credits, _SUBSCRIPTION), _kind, engine="claude", now=1000.0 + elapsed)
    assert ordered == ((_SUBSCRIPTION, credits) if reordered else (credits, _SUBSCRIPTION))


def test_credit_source_ignores_unrelated_settings(tmp_path: pathlib.Path) -> None:
    config = tmp_path / "config.json"
    reference = _credits_reference(config, "ANTHROPIC_API_KEY=credits-a\n")
    before = api_credits.credit_source(reference)
    config.write_text(json.dumps({"claude_credits_env": "ANTHROPIC_API_KEY=credits-a\n", "unrelated": "y"}), encoding="utf-8")
    assert before is not None
    assert api_credits.credit_source(reference) == before
    assert api_credits.credit_source(env_values.reference(tmp_path / "missing.json", "claude_credits_env")) is None


def test_only_newer_fresh_success_confirms_the_same_claude_credits(tmp_path: pathlib.Path, monkeypatch) -> None:
    config = tmp_path / "config.json"
    reference = _credits_reference(config, "ANTHROPIC_API_KEY=credits-a\n")
    source = api_credits.credit_source(reference)
    assert source
    now = 10000.0
    monkeypatch.setattr(api_credits.time, "time", lambda: now)
    with runtime_environment.bind(_caller(tmp_path)):
        api_credits.record_claude_success(source, now)
        api_credits.record_claude_success(source, now - _TTL)
    with runtime_environment.bind(_caller(tmp_path)):
        assert api_credits.claude_confirmed(reference)
        assert not api_credits.claude_confirmed(None)
        _credits_reference(config, "ANTHROPIC_API_KEY=credits-b\n")
        assert not api_credits.claude_confirmed(reference)
        _credits_reference(config, "ANTHROPIC_API_KEY=credits-a\n")
        now -= 1
        assert not api_credits.claude_confirmed(reference)
        now += _TTL
        assert api_credits.claude_confirmed(reference)
        now += 1
        assert not api_credits.claude_confirmed(reference)
        api_credits.record_shortage("claude", source=source)
        api_credits.record_claude_success(source, now)
        assert not api_credits.claude_confirmed(reference)
        now += 1
        api_credits.record_claude_success(source, now)
        assert api_credits.claude_confirmed(reference)
        assert api_credits.shortage_since("claude", reference, now) is None
        now += 1
        api_credits.record_shortage("claude", source=source)
        assert not api_credits.claude_confirmed(reference)
        assert api_credits.shortage_since("claude", reference, now) == now


@pytest.mark.parametrize(("elapsed", "reordered"), [(0.0, True), (_TTL, False)])
def test_codex_shortage_seen_in_another_conversation_reorders_within_ttl(
    tmp_path: pathlib.Path, elapsed: float, reordered: bool
) -> None:
    with runtime_environment.bind(_caller(tmp_path)):
        api_credits.record_shortage("codex", now=1000.0)
    entries = (("credits", "a"), ("subscription", "b"))
    with runtime_environment.bind(_caller(tmp_path)):
        ordered = api_credits.order(entries, lambda item: item[0], engine="codex", now=1000.0 + elapsed)
    assert ordered == ((entries[1], entries[0]) if reordered else entries)
