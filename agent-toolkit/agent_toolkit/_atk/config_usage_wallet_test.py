import json
import pathlib

import pytest

from agent_toolkit._atk import usage_refresh
from agent_toolkit._common import payg_budget, payg_spending
from agent_toolkit._testing.config_support import _isolate_platformdirs, _isolate_serve_environment_fixture, _main

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


def test_usage_shows_the_estimate_of_running_turns_and_the_remaining_room(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "25")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ACCOUNT", "shared")
    monkeypatch.setattr(usage_refresh, "ensure_fresh", lambda **_kwargs: None)
    monkeypatch.setattr(
        payg_budget, "_cached_weekly_spend", lambda engine, *_args: (7.5, 0.5) if engine == "claude" else (0.0, 0.0)
    )
    spending = payg_spending.Spending(
        tmp_path / "wallet",
        "demo",
        claude_home=tmp_path / "claude",
        codex_home=tmp_path / "codex",
        state_root=tmp_path / "state",
    )
    monkeypatch.setattr(payg_spending, "default", lambda: spending)
    monkeypatch.setattr(spending, "estimate_usd", lambda *_args: 4.0)
    budget = payg_budget.check_payg_budget("claude", "25", account="shared")
    spending.open(budget, launch="fixture", turn="1", model="fixture", role="delegate")
    assert spending.reserved_usd("claude") == 4.0
    assert _main(tmp_path, "config", "usage") == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Claude 従量課金 週次予算"))
    assert "日曜0:00 JST起点" in line
    assert "未計上の見込み=$4.00" in line and "新しい起動に使える額=$13.00" in line, line
    assert spending.reserved_usd("claude") == 4.0
    assert _main(tmp_path, "config", "usage", "--json") == 0
    shown = json.loads(capsys.readouterr().out)["payg_budget"]["claude"]
    assert (shown["budget_usd"], shown["used_usd"], shown["remaining_usd"]) == (25.0, 7.5, 17.5)
