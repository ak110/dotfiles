import datetime
import json

import pytest
import quart

from agent_toolkit._agents_server import launch_admission
from agent_toolkit._atk import claude_connection, codex_connection, config, config_resolution, config_usage, usage_refresh
from agent_toolkit._atk.serve import retained, usage_routes
from agent_toolkit._common import payg_budget, payg_spending, session_cost
from agent_toolkit._testing.config_support import _isolate_platformdirs, _isolate_serve_environment_fixture, _main

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


def _weekly_payg_entries(engine, sunday):
    rows = []
    if engine == "codex":
        rows.append({"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}})
    total = 0
    token_usage = ((-1, 750_000), (1, 250_000)) if engine == "claude" else ((-1, 150_000), (1, 50_000))
    for seconds, tokens in token_usage:
        timestamp = (sunday + datetime.timedelta(seconds=seconds)).isoformat()
        if engine == "claude":
            rows.append(
                {
                    "type": "assistant",
                    "timestamp": timestamp,
                    "message": {"id": str(seconds), "model": "claude-opus-5-5", "usage": {"input_tokens": tokens}},
                }
            )
        else:
            total += tokens
            rows.append(
                {
                    "type": "event_msg",
                    "timestamp": timestamp,
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"output_tokens": tokens},
                            "total_token_usage": {"output_tokens": total, "total_tokens": total},
                        },
                    },
                }
            )
    return rows


pytestmark = pytest.mark.usefixtures("subscription_only_backend")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "budget", "used", "remaining", "total", "allowed", "first"),
    [
        ("claude", "3", 1, 2, 4, True, "payg"),
        ("claude", "1", 1, 0, 4, False, "subscription"),
        ("claude", "5", 1, 4, 4, True, "payg"),
        ("codex", "4.5", 1.5, 3, 6, True, "payg"),
        ("codex", "1.5", 1.5, 0, 6, False, "subscription"),
        ("codex", "7.5", 1.5, 6, 6, True, "payg"),
    ],
)
async def test_payg_week_boundary_corrects_accounting_and_permission(
    tmp_path, monkeypatch, capsys, engine, budget, used, remaining, total, allowed, first
) -> None:
    monkeypatch.setattr(usage_refresh, "ensure_fresh", lambda **_kwargs: None)
    sunday = datetime.datetime(2026, 11, 29, 0, 0, tzinfo=payg_budget.JST)
    monkeypatch.setattr(config_usage.time, "time", (sunday + datetime.timedelta(seconds=2)).timestamp)
    session_id = "86def2a3-00e4-4c3c-ba2f-955054203b6f"
    provider = "payg-test-provider"
    record_path = (
        tmp_path / "claude" / "projects" / "work" / f"{session_id}.jsonl"
        if engine == "claude"
        else tmp_path / "codex" / "archived_sessions" / f"rollout-2026-11-28T23-59-59-{session_id}.jsonl"
    )
    record_path.parent.mkdir(parents=True)
    rows = _weekly_payg_entries(engine, sunday)
    record_path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    assert session_cost.estimate_record(session_cost.CostRecord(session_id, engine, rows)).to_json()["known_usd"] == total
    instant = [sunday - datetime.timedelta(seconds=2)]
    spending = payg_spending.Spending(clock=lambda: instant[0])
    monkeypatch.setattr(payg_spending, "_default", spending)
    status = payg_budget.PaygBudgetStatus(engine, "unlimited", None, True, 0.0, sunday, True)
    model = "claude-opus-5-5" if engine == "claude" else "gpt-5.6-sol"
    turn = spending.open(status, launch=session_id, turn="1", model=model, role="delegate", session_id=session_id)
    instant[0] = sunday + datetime.timedelta(seconds=2)
    spending.end(turn, "finished")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{engine.upper()}_PAYG_WEEKLY_BUDGET_USD", budget)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_PROVIDER", provider)
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda _now=None: sunday)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    # 使用額は測ってからの経過で増えると見込むため、試験の遅さで許可の判定が変わらないよう時計を止める。
    # pyfltr: allow-comment(判断の理由)
    monkeypatch.setattr(payg_budget, "monotonic", lambda: 100.0)
    monkeypatch.setattr(config_resolution, "_orchestrator_weekly_high_utilization", lambda _engine: False)
    assert _main(tmp_path, "config", "usage", "--json") == 0
    cli = json.loads(capsys.readouterr().out)["payg_budget"][engine]
    assert (cli["used_usd"], cli["remaining_usd"], cli["allowed"]) == (used, remaining, allowed)
    assert set(cli) == {
        "engine",
        "setting",
        "budget_usd",
        "unlimited",
        "used_usd",
        "remaining_usd",
        "week_start",
        "allowed",
        "account",
        "own_used_usd",
        "shared_hosts",
        "stale_hosts",
        "missing_hosts",
        "budget_settings",
    }
    app = quart.Quart(__name__)
    usage_routes.register_usage_routes(app)
    store = retained.for_app(app)
    sample = store.samples.setdefault(("budget", ""), retained.Sample())
    await store.refresh("budget", "", sample)
    response = await app.test_client().get("/api/usage")
    assert response.status_code == 200
    display = (await response.get_json())["payg_snapshot"]["budgets"][engine]
    assert (display["used_usd"], display["remaining_usd"]) == (used, remaining)
    assert config.connection_order(engine, "worker", payg_mode="only") == (("payg",) if allowed else ())

    orders = []
    if engine == "claude":
        monkeypatch.setattr(claude_connection, "managed", lambda: True)
        monkeypatch.setattr(
            claude_connection, "_api_env_file", lambda kind: ("fake.env", None) if kind == "payg" else (None, None)
        )
        monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
        orders = [item.kind for item in claude_connection.candidates("cli", env={}, cli=True).connections]
    else:
        orders = [kind for kind, _ in codex_connection.provider_entries("cli")]
    assert orders == ([first, "subscription"] if allowed else ["subscription"])
    candidate = (engine, "isolated-fixture", "medium")
    assert launch_admission.payg_pass_candidates([candidate], "execute") == ([candidate] if allowed else [])
