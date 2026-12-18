"""agent-toolkit/agent_toolkit/_agents_server/api_credits.py のテスト。"""

import json
import pathlib
from collections.abc import Iterator

import pytest

from agent_toolkit._agents_server import api_credits
from agent_toolkit._atk import claude_connection
from agent_toolkit._common import env_values, runtime_environment, usage_observation

_CREDITS = claude_connection.Connection("credits", "credits.env", ("credits.env",))
_SUBSCRIPTION = claude_connection.Connection("subscription", isolation_env_files=("credits.env",))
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
    """観測から一定時間内はcreditsを後ろへ回して残し、期限を過ぎたら通常の順序へ戻す。"""
    api_credits.record_shortage("claude", now=1000.0)
    ordered = api_credits.order((_CREDITS, _SUBSCRIPTION), _kind, engine="claude", now=1000.0 + elapsed)
    assert ordered == ((_SUBSCRIPTION, _CREDITS) if reordered else (_CREDITS, _SUBSCRIPTION))


def test_observation_is_kept_per_engine() -> None:
    api_credits.record_shortage("codex", now=0.0)
    assert api_credits.shortage_active("codex", now=1.0)
    assert not api_credits.shortage_active("claude", now=1.0)
    providers = (("credits", "credit-provider"), ("subscription", "openai"))
    assert api_credits.order(providers, lambda item: item[0], engine="codex", now=1.0) == providers[::-1]


def test_wall_clock_observation_is_saved_but_does_not_control_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_credits.time, "time", lambda: 1_800_000_000.0)
    api_credits.record_shortage("claude", now=1.0)
    api_credits.clear()
    assert usage_observation.read_credit_shortage("claude") == 1_800_000_000.0
    assert not api_credits.shortage_active("claude", now=2.0)


def test_clear_forgets_observation() -> None:
    api_credits.record_shortage("claude", now=0.0)
    api_credits.clear()
    assert not api_credits.shortage_active("claude", now=1.0)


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
    return runtime_environment.CallerContext({}, tmp_path)


def _credits_reference(config: pathlib.Path, value: str) -> str:
    config.write_text(json.dumps({"claude_credits_env": value, "unrelated": "x"}), encoding="utf-8")
    return env_values.reference(config, "claude_credits_env")


@pytest.mark.parametrize(
    ("elapsed", "changed_value", "reordered"), [(0.0, False, True), (_TTL, False, False), (0.0, True, False)]
)
def test_claude_shortage_seen_in_another_conversation_reorders_same_credit_setting(
    tmp_path: pathlib.Path, elapsed: float, changed_value: bool, reordered: bool
) -> None:
    """会話Aの残高不足は、同じクレジット設定の値で期限内なら会話Bの接続順でもcreditsを後ろへ回す。  pyfltr: allow-comment"""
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


@pytest.mark.parametrize(("elapsed", "reordered"), [(0.0, True), (_TTL, False)])
def test_codex_shortage_seen_in_another_conversation_reorders_within_ttl(
    tmp_path: pathlib.Path, elapsed: float, reordered: bool
) -> None:
    """Codexの残高不足は、期限内なら別の会話の接続順でもcreditsを後ろへ回す。  pyfltr: allow-comment"""
    with runtime_environment.bind(_caller(tmp_path)):
        api_credits.record_shortage("codex", now=1000.0)
    entries = (("credits", "a"), ("subscription", "b"))
    with runtime_environment.bind(_caller(tmp_path)):
        ordered = api_credits.order(entries, lambda item: item[0], engine="codex", now=1000.0 + elapsed)
    assert ordered == ((entries[1], entries[0]) if reordered else entries)


@pytest.mark.parametrize("first_scoped", [False, True])
@pytest.mark.parametrize("both_unscoped", [False, True])
def test_reclaimed_caller_preserves_only_unambiguous_unscoped_observation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, first_scoped: bool, both_unscoped: bool
) -> None:
    monkeypatch.setattr(api_credits, "_save_shortage", lambda *_args: None)
    receiving = _caller(tmp_path)
    incoming = _caller(tmp_path)
    kinds = (None, None) if both_unscoped else (("synthetic-source", None) if first_scoped else (None, "synthetic-source"))
    with runtime_environment.bind(incoming):
        api_credits.record_shortage("claude", now=100.0, source=kinds[1])
    with runtime_environment.bind(receiving):
        api_credits.record_shortage("claude", now=100.0, source=kinds[0])
        api_credits.merge_caller_observations(incoming.credit_shortages)
        assert api_credits.shortage_active("claude", now=101.0)
        choices = api_credits.order((_CREDITS, _SUBSCRIPTION), _kind, engine="claude", now=101.0)
    assert choices == ((_SUBSCRIPTION, _CREDITS) if both_unscoped else (_CREDITS, _SUBSCRIPTION))
