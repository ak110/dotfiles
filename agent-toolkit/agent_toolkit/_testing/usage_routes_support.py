import pathlib

import pytest
import quart

from agent_toolkit._atk.serve import retained, settings_routes, shell_routes, usage_routes
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._common import payg_budget, state_paths, usage_observation
from agent_toolkit._testing import isolation


def measured_spend(monkeypatch: pytest.MonkeyPatch, amounts: float | dict[str, float]) -> None:
    def spend(engine: str, *, measurement: payg_budget._Measurement, **_: object) -> float:
        measurement.complete = True
        return amounts[engine] if isinstance(amounts, dict) else amounts

    monkeypatch.setattr(payg_budget, "gemini_models", lambda: (frozenset({"gemini"}), ""))
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", spend)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})


@pytest.fixture(name="usage_client")
def usage_client(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    isolation.allow_usage_refresh(monkeypatch)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    usage_routes.register_usage_routes(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 28766))
    return app.test_client()


async def tick(client, source: str, host: str = "") -> None:
    store = retained.for_app(client.app)
    sample = store.samples.setdefault((source, host), retained.Sample())
    await store.refresh(source, host, sample)
