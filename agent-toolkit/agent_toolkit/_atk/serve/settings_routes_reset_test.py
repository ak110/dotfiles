import pytest
import quart

from agent_toolkit._atk import config_screen
from agent_toolkit._atk.serve import settings_routes, shell_routes
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._testing import fixed_responses


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_generic_settings_api_never_writes_reset_settings(monkeypatch, remote) -> None:
    calls = []
    monkeypatch.setattr(config_screen, "update_settings", lambda payload: calls.append(("local", payload)))
    fixed_responses.hosts(monkeypatch, ("old-host",))
    monkeypatch.setattr(settings_routes, "_remote_update", lambda host, payload, *_: calls.append((host, payload)))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    client = app.test_client()
    url = "/api/settings?host=old-host" if remote else "/api/settings"
    for payload in (
        {"action": "set", "key": "codex_auto_reset", "value": "true"},
        {"action": "set", "key": "claude_auto_reset", "value": "true"},
        {"action": "set", "key": "usage_reset_permissions", "value": "[]"},
        {"action": "reset-reissue", "id": "old"},
    ):
        assert (await client.post(url, json=payload)).status_code == 400
    assert not calls
    allowed = {"action": "set", "key": "session_review_auto_start", "value": "false"}
    assert (await client.post(url, json=allowed)).status_code == 200
    assert calls == [("old-host" if remote else "local", allowed)]
