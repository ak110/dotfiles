from __future__ import annotations

import functools
import json
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agent_operations,
    child_environment,
    codex_auto_reset,
    codex_weekly_reserve,
    configured_model,
    runner_client,
    runner_manager,
    session_handoff,
    session_views,
    state,
)
from agent_toolkit._atk import (
    claude_connection,
    claude_usage_refresh,
    codex_connection,
    config,
    config_resolution,
    lane_records,
    payg_launch,
    usage_limit_policy,
    usage_refresh,
)
from agent_toolkit._atk.loop import surplus
from agent_toolkit._common import agents_db, connection_limit, runtime_environment, usage_observation, usage_settings
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.config_support import observe_stopping_subscriptions
from agent_toolkit._testing.delegation_flow_support import _REQUEST
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import Place, conversation, ended
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_MODELS = "codex:gpt-test/low,claude:haiku/low"
_PAID = {
    "claude_credits_env": "ANTHROPIC_API_KEY=credits\n",
    "claude_payg_env": "ANTHROPIC_API_KEY=paid\n",
    "claude_payg_weekly_budget_usd": "unlimited",
    "codex_credits_provider": "credit-provider",
    "codex_payg_provider": "paid-provider",
    "codex_payg_weekly_budget_usd": "unlimited",
}


@pytest.fixture(name="seen")
def _seen(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    seen: list[dict[str, str]] = []
    for name in ("_start_until_initialized", "_deliver_message"):
        original = getattr(runner_manager.RunnerManager, name)

        def recording(original: Any) -> Any:
            async def observed(self: Any, *args: Any, **options: Any) -> Any:
                seen.append(child_environment.inherited())
                return await original(self, *args, **options)

            return observed

        monkeypatch.setattr(runner_manager.RunnerManager, name, recording(original))
    return seen


def _limits(seen: list[dict[str, str]]) -> list[str | None]:
    return [environment.get(connection_limit.ENV) for environment in seen]


def _shown(agent_id: str) -> dict[str, Any]:
    return session_views.details(session_views.viewer(runtime_environment.environment()), agent_id)


async def _start(cwd: pathlib.Path, **options: Any) -> dict[str, Any]:
    return await agent_operations.start(
        str(cwd), prompt=_REQUEST, mode="delegate", model_type=_MODELS, model_override="user_instruction", **options
    )


@pytest.mark.asyncio
async def test_the_limit_survives_followup_handoff_and_reaches_descendants(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, str]]
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    async with conversation(tmp_path, monkeypatch):
        started = await _start(caller, subscription_only="claude")
        agent_id = started["session_id"]
        with agents_db.connect() as connection:
            launcher = connection.execute("SELECT launcher FROM agents WHERE id=?", (agent_id,)).fetchone()["launcher"]
        assert surplus.subscription_only_working(launcher) == {"claude": 1}
        assert surplus.subscription_only_working("other") == {}
        place.release.set()
        assert _shown(agent_id)["engine"] == "claude", "候補の先頭のCodexへ移らない"
        assert connection_limit.current() is None, "頼んだ側の接続は変えない"
        await ended(agent_id)
        assert surplus.subscription_only_working(launcher) == {}
        await agent_operations.send_message(agent_id, "追加の指示")
        await ended(agent_id)
        for _ in range(2):
            assert (await agent_operations.start(handoff_from=agent_id))["session_id"] == agent_id
            await ended(agent_id)
        await agent_operations.send_message(agent_id, "後任への指示")
        await ended(agent_id)
    assert _limits(seen) == ["claude:subscription"] * 5
    assert [environment.get(connection_limit.NO_PAYG_ENV) for environment in seen] == ["1"] * 5
    with agents_db.connect() as connection:
        saved = agents_db.agent(connection, agent_id)
        assert saved is not None
        assert connection_limit.read(json.loads(saved["caller"])["environment"]) == connection_limit.ConnectionLimit(
            "claude", "subscription", prepaid=True
        )

    for _generation in range(2):
        inherited = {name: seen[-1][name] for name in seen[-1] if name.startswith("AGENT_TOOLKIT_CON")}
        async with conversation(tmp_path, monkeypatch, **inherited):
            child = await _start(caller)
            await ended(child["session_id"])
            assert _shown(child["session_id"])["engine"] == "claude"
            with pytest.raises(ActionableError, match="固定"):
                await _start(caller, subscription_only="codex")
        assert _limits(seen)[-1] == "claude:subscription"


@pytest.mark.asyncio
async def test_a_start_without_the_option_is_not_limited(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, str]]
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        await ended((await _start(caller))["session_id"])
    assert _limits(seen) == [None]


@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
def test_the_command_line_option_limits_the_launch(
    caller: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], engine: str
) -> None:
    launched: list[dict[str, str]] = []

    async def start(*_args: Any, **_options: Any) -> dict[str, Any]:
        launched.append(dict(runtime_environment.environment()))
        raise ActionableError("起動の直前で止める", next_action="なし")

    monkeypatch.setattr(runner_client, "start", start)
    with pytest.raises(SystemExit):
        atk.main(["agents", "start", "-C", str(caller), "--role", "explore", "--subscription-only", engine, _REQUEST])
    assert launched, capsys.readouterr()
    given = connection_limit.subscription_only(engine, {})
    assert {name: launched[0].get(name) for name in given} == given


@pytest.fixture(name="paid")
def _paid(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    observe_stopping_subscriptions()
    config.save_mutable_settings(_PAID)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-subscription")
    return tmp_path


def _bound(engine: str, cwd: pathlib.Path) -> Any:
    environment = connection_limit.subscription_only(engine, runtime_environment.environment())
    return runtime_environment.bind(runtime_environment.CallerContext(environment, cwd))


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_paid_connections_are_never_offered(paid: pathlib.Path, engine: str) -> None:
    other = "codex" if engine == "claude" else "claude"
    for role in ("delegate", "orchestrate", "cli"):
        assert "payg" in config_resolution.connection_order(engine, role), "固定しなければ使える前提"
    with _bound(engine, paid):
        for role in ("delegate", "orchestrate", "cli"):
            expected = ("subscription",) if role == "cli" else ("credits", "subscription")
            assert config_resolution.connection_order(engine, role) == expected
            assert config_resolution.connection_order(engine, role, payg_mode="only") == ()
            assert config_resolution.connection_order(other, role) == ()
        assert [item.kind for item in claude_connection.candidates("delegate").connections] == (
            ["credits", "subscription"] if engine == "claude" else []
        )
        assert [kind for kind, _ in codex_connection.provider_entries("delegate")] == (
            ["credits", "subscription"] if engine == "codex" else []
        )
        assert not payg_launch.available("claude", "execute") and not payg_launch.available("codex", "execute")
        assert not config_resolution.payg_turn_fits(engine, model=None, role="delegate")
        for limit_type in ("five_hour", "seven_day"):
            assert usage_limit_policy.routes(engine, limit_type) == ("wait",)


def test_agy_surplus_uses_credits_then_subscription_and_forbids_payg(
    paid: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._common import payg_budget, payg_spending

    config.save_mutable_settings(
        {
            "gemini_credits_api_key": "credits-key",
            "gemini_payg_api_key": "payg-key",
            "gemini_payg_weekly_budget_usd": "unlimited",
        }
    )
    monkeypatch.setattr(payg_budget, "gemini_models", lambda: ({"gemini-2.5-pro": (1.0, 2.0)}, None))
    assert config_resolution.agy_payments("gemini-2.5-pro") == ("credits", "subscription", "payg")
    with _bound("agy", paid):
        assert config_resolution.agy_payments("gemini-2.5-pro") == ("credits", "subscription")
        assert not config_resolution.agy_payg_ready("gemini-2.5-pro")
        with pytest.raises(payg_spending.Refused, match="従量課金を使わない"):
            config_resolution.open_payg_turn("gemini", launch="l1", turn="1", model="gemini-2.5-pro", role="delegate")


def test_claude_surplus_falls_back_from_credits_to_subscription_then_waits(paid: pathlib.Path) -> None:
    from agent_toolkit._agents_server import api_credits, connection_plan
    from agent_toolkit._atk import claude_connection_plan
    from agent_toolkit._common import claude_usage_limit

    with _bound("claude", paid):
        session = state.SessionState(
            "s1", str(paid), engine="claude", model="haiku", model_type="execute", claude_connection="credits"
        )
        credit_file = claude_connection.configured_connection("credits").api_env_file
        assert credit_file is not None
        api_credits.record_shortage("claude", source=api_credits.credit_source(credit_file))
        decision = connection_plan.plan(session, observe=False)
        assert isinstance(decision, claude_connection_plan.Move)
        assert decision.connection.kind == "subscription"

        session.claude_connection = "subscription"
        limit = claude_usage_limit.UsageLimitState("rejected", "seven_day", int(time.time()) + 3600)
        session.claude_blocks["subscription"] = claude_connection_plan.Block(
            "usage_limit", time.time(), time.time() + 3600, limit=limit
        )
        waiting = connection_plan.plan(session, observe=False)
        assert isinstance(waiting, claude_connection_plan.Wait)
        assert "従量課金を使わない" in (waiting.payg_reason or "")


def test_unconfigured_claude_surplus_does_not_inherit_api_key(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    observe_stopping_subscriptions()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-unconfigured-payg")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-subscription")
    assert not claude_connection.managed(), "未登録環境の前提"
    with _bound("claude", tmp_path):
        selected = claude_connection.configured_connection("subscription")
        assert selected.kind == "subscription"
        prepared = claude_connection.connection_environment(runtime_environment.environment(), selected)
        assert "ANTHROPIC_API_KEY" not in prepared


def test_codex_that_would_continue_on_purchased_credits_does_not_start(paid: pathlib.Path) -> None:
    now = time.time()
    profile = {"account": "fixture", "billing_account": "fixture", "billing_observed_at": now, "individual_limit": None}
    usage_settings.record_metadata("codex", {**profile, "credits": {"unlimited": False, "hasCredits": True, "balance": "10"}})
    assert "subscription" in config_resolution.allocation_kinds("codex"), "固定しなければ使える前提"
    with _bound("codex", paid):
        assert config_resolution.allocation_kinds("codex") == frozenset({"credits", "subscription"})
    config.save_mutable_settings({"codex_credits_provider": ""})
    with _bound("codex", paid):
        assert config_resolution.allocation_kinds("codex") == frozenset()
        with pytest.raises(ValueError, match="許可していない"):
            codex_connection.configured_provider("subscription")


def test_codex_waits_for_the_reset_without_spending_a_reset_credit(paid: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_AUTO_RESET", "true")
    limit_policies.use(monkeypatch, "codex", wait="never")
    assert codex_auto_reset.enabled() and not usage_limit_policy.should_wait("codex", "seven_day")
    with _bound("codex", paid):
        assert not codex_auto_reset.enabled() and not codex_auto_reset.enabled_for("fixture")
        assert usage_limit_policy.should_wait("codex", "seven_day") and usage_limit_policy.should_wait("codex", None)
        assert codex_weekly_reserve.blocking_limit() is None


@pytest.mark.asyncio
async def test_a_limited_conversation_is_not_handed_to_another_product(
    paid: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        config,
        "parse_unresolved_model_candidates",
        lambda _stage, **_options: [("agy", "gemini-test", "medium"), ("codex", "gpt-test", "medium")],
    )
    session = state.SessionState("limited", str(paid), engine="codex", model="gpt-test", model_type="execute")
    monkeypatch.setattr(configured_model, "_engine_pass1_available", lambda *_args, **_options: True)
    assert await configured_model.changed_model_error(session) is not None, "固定しなければ別の製品へ引き継ぐ前提"
    with _bound("codex", paid):
        assert await configured_model.changed_model_error(session) is None


@pytest.mark.asyncio
async def test_a_model_outside_the_subscription_is_refused(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        with pytest.raises(ActionableError, match="サブスクリプションの枠で使える"):
            await agent_operations.start(
                str(caller),
                prompt=_REQUEST,
                mode="delegate",
                model_type="claude:fable/low",
                model_override="user_instruction",
                subscription_only="claude",
            )
    assert not place.prompts


def _fable_report(now: float) -> None:
    window = {"percent": 5, "resets_at": now + 86400}
    limits = [
        {"kind": "weekly_all", **window},
        {"kind": "weekly_scoped", **window, "scope": {"model": {"display_name": "Fable"}}},
    ]
    usage_refresh.record_claude_report(
        {"rate_limits": {"limits": limits, "extra_usage": {"is_enabled": False}}}, account="fixture", contract="team"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("option", [False, True])
@pytest.mark.parametrize("included", [True, False])
async def test_a_model_is_refused_only_after_the_usage_is_read_again(
    included: bool,
    option: bool,
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    with monkeypatch.context() as past:
        past.setattr(time, "time", lambda: now - 2 * usage_observation.FRESH_SECONDS)
        _fable_report(now)
    observe_stopping_subscriptions()
    assert not config_resolution.subscription_covers_model("claude", "fable"), "観測が古い前提"
    fetched: list[str] = []

    def refresh(selected: claude_connection.Connection, _environment: object, **_options: object) -> None:
        fetched.append(selected.kind)
        if included:
            _fable_report(time.time())

    monkeypatch.setattr(usage_refresh, "refresh_disabled", lambda: False)
    monkeypatch.setattr(claude_usage_refresh, "refresh_claude", refresh)
    place.release.set()
    fixed = {} if option else {connection_limit.ENV: "claude:subscription"}
    async with conversation(tmp_path, monkeypatch, **fixed):
        launch = functools.partial(
            agent_operations.start,
            str(caller),
            prompt=_REQUEST,
            mode="delegate",
            model_type="claude:fable/low",
            model_override="user_instruction",
            subscription_only="claude" if option else None,
        )
        if included:
            started = await launch()
            assert _shown(started["session_id"])["model"] == "fable"
            await ended(started["session_id"])
        else:
            with pytest.raises(ActionableError, match="サブスクリプションの枠で使える"):
                await launch()
    assert fetched and set(fetched) == {"subscription"}
    assert bool(place.prompts) == included


@pytest.mark.asyncio
async def test_an_agent_in_a_surplus_lane_is_limited_without_the_option(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, str]]
) -> None:
    record = {"lane": "lane-01", "display_lane": "lane-01", "worktree": str(caller), "subscription_only": "claude"}
    monkeypatch.setattr(
        lane_records, "list_resources", lambda: {"records": [{"record_path": str(tmp_path / "lane.json"), "record": record}]}
    )
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        started = await _start(caller)
        await ended(started["session_id"])
        with pytest.raises(ActionableError, match="固定"):
            await _start(caller, subscription_only="codex")
        outside = tmp_path / "outside"
        outside.mkdir()
        await ended((await _start(outside))["session_id"])
    assert _limits(seen) == ["claude:subscription", None]
