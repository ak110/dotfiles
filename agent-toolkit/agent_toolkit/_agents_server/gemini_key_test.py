from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import quart

from agent_toolkit._agents_server import antigravity
from agent_toolkit._atk import config_settings, usage_control
from agent_toolkit._atk.serve import settings_routes, shell_routes
from agent_toolkit._atk.serve.config import ServeConfig
from agent_toolkit._common import antigravity_cli, env_values
from agent_toolkit._testing.config_support import _isolate_platformdirs, _isolate_serve_environment_fixture, _main

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]

_KEY = "gemini_api_key"


@pytest.mark.asyncio
async def test_key_changes_are_local_and_never_shown(tmp_path: Path, capsys, monkeypatch):
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: ())
    first, second = "dummy-for-cli", "dummy-for-settings"
    assert _KEY not in config_settings.SHARED_SETTING_KEYS
    assert not usage_control.projection()["google_benefit"]["key_registered"]
    await app.startup()
    try:
        client = app.test_client()
        assert _main(tmp_path, "config", "set", _KEY, first) == 0
        assert first not in config_settings.config_file_path().read_text()
        response = await client.get("/api/settings")
        data = await response.get_json()
        assert first not in json.dumps(data)
        assert data["settings"][_KEY]["secret"] and data["settings"][_KEY]["saved"] == env_values.MASK

        async def save(value, status):
            response = await client.post("/api/settings", json={"action": "set", "key": _KEY, "value": value})
            assert response.status_code == status
            assert second not in await response.get_data(as_text=True)

        await save(second, 200)
        assert config_settings.load_config()[_KEY] == second
        await save(env_values.MASK, 400)
        assert config_settings.load_config()[_KEY] == second
        assert _main(tmp_path, "config", "get", _KEY) == 0
        assert _main(tmp_path, "config", "show") == 0
        assert _main(tmp_path, "config", "snapshot", "--read-only") == 0
        out, err = capsys.readouterr()
        assert env_values.MASK in out
        assert not any(secret in out + err for secret in (first, second))
        assert usage_control.projection()["google_benefit"]["key_registered"]
        await save("", 200)
        assert not config_settings.load_config().get(_KEY)
        assert _main(tmp_path, "config", "get", _KEY) == 0
        assert not capsys.readouterr().out.strip()
        await save(first, 200)
        assert _main(tmp_path, "config", "set", _KEY, "--clear") == 0
        assert not usage_control.projection()["google_benefit"]["key_registered"]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_google_benefit_cannot_enable_api(monkeypatch):
    env = {"GEMINI_API_KEY": "dummy", "Google_API_Key": "dummy", "PATH": "fixture"}
    assert "GEMINI_API_KEY" not in antigravity_cli.launch_environment(env)
    monkeypatch.setattr(antigravity, "_delegation_binary", lambda _env: "agy")
    manager = antigravity.AntigravityManager({}, AsyncMock())
    command = await manager.prepare_command("通常の作業", "gemini", "medium", None, env)
    assert set(env) <= {"PATH", antigravity_cli.AUTO_UPDATE_ENV}
    assert "--settings" not in command
    assert not usage_control.projection()["google_benefit"]["available"]
