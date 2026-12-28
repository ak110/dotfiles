from __future__ import annotations

import pathlib

import pytest
import quart

from agent_toolkit._atk import glatasks
from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import glatasks_routes, state


@pytest.mark.asyncio
async def test_glatasks_oauth_routes_status_start_callback_disconnect(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("https://tasks.example.com", "AI依頼"))
    monkeypatch.setattr(
        glatasks,
        "start_oauth",
        lambda url, redirect_uri: (
            f"{url}/oauth/authorize?state=st-1&redirect_uri={redirect_uri}",
            {
                "url": url,
                "client_id": "cid-1",
                "redirect_uri": redirect_uri,
                "code_verifier": "ver-1",
                "state": "st-1",
                "token_endpoint": f"{url}/oauth/token",
                "mcp_endpoint": f"{url}/mcp",
                "created_at": 10**12,
            },
        ),
    )

    def fake_finish(pending: dict[str, object], code: str) -> dict[str, object]:
        assert code == "code-123"
        record = {
            "url": pending["url"],
            "client_id": pending["client_id"],
            "token_endpoint": pending["token_endpoint"],
            "mcp_endpoint": pending["mcp_endpoint"],
            "access_token": "tok-abc",
            "refresh_token": "ref-abc",
            "expires_at": 10**12,
        }
        glatasks.save_auth(record)
        return record

    monkeypatch.setattr(glatasks, "finish_oauth", fake_finish)

    app = quart.Quart(__name__)
    glatasks_routes.register(app)
    client = app.test_client()

    before = await (await client.get("/api/glatasks/status")).get_json()
    assert before["connected"] is False and before["url"] == "https://tasks.example.com"

    started = await client.post("/api/glatasks/oauth/start", json={})
    assert started.status_code == 200
    assert "state=st-1" in (await started.get_json())["authorize_url"]

    cb = await client.get("/api/glatasks/oauth/callback?state=st-1&code=code-123")
    assert cb.status_code == 200
    assert "連携が完了しました" in (await cb.get_data(as_text=True))

    after = await (await client.get("/api/glatasks/status")).get_json()
    assert after["connected"] is True and after["url_matches"] is True

    disc = await client.post("/api/glatasks/oauth/disconnect")
    assert disc.status_code == 200
    assert (await disc.get_json())["removed"] is True
    assert (await (await client.get("/api/glatasks/status")).get_json())["connected"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "prefix", "expected_redirect_uri", "expected_settings_url"),
    [
        (
            {
                "Host": "localhost:28766",
                "X-Forwarded-Host": "euryale.example.com",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Prefix": "/atk",
            },
            "/atk",
            "https://euryale.example.com/atk/api/glatasks/oauth/callback",
            "/atk/settings?group=integrations",
        ),
        (
            {
                "Host": "localhost:28766",
                "X-Forwarded-Host": "euryale.example.com:8443",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Prefix": "/atk",
            },
            "/atk",
            "https://euryale.example.com:8443/atk/api/glatasks/oauth/callback",
            "/atk/settings?group=integrations",
        ),
        (
            {"Host": "localhost:28766"},
            "",
            "http://localhost:28766/api/glatasks/oauth/callback",
            "/settings?group=integrations",
        ),
    ],
)
async def test_glatasks_oauth_redirect_uri_uses_forwarded_host_through_create_app(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    prefix: str,
    expected_redirect_uri: str,
    expected_settings_url: str,
) -> None:
    captured_redirect_uris: list[str] = []
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("https://tasks.example.com", "AI依頼"))

    def fake_start(url: str, redirect_uri: str) -> tuple[str, dict[str, object]]:
        captured_redirect_uris.append(redirect_uri)
        return (
            f"{url}/oauth/authorize?state=st-1&redirect_uri={redirect_uri}",
            {
                "url": url,
                "client_id": "cid-1",
                "redirect_uri": redirect_uri,
                "code_verifier": "ver-1",
                "state": "st-1",
                "token_endpoint": f"{url}/oauth/token",
                "mcp_endpoint": f"{url}/mcp",
                "created_at": 10**12,
            },
        )

    monkeypatch.setattr(glatasks, "start_oauth", fake_start)
    monkeypatch.setattr(glatasks, "finish_oauth", lambda pending, code: {"access_token": "tok-abc"})

    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()

    started = await client.post(f"{prefix}/api/glatasks/oauth/start", json={}, headers=headers)
    assert started.status_code == 200
    assert captured_redirect_uris == [expected_redirect_uri]
    assert f"redirect_uri={expected_redirect_uri}" in (await started.get_json())["authorize_url"]

    cb = await client.get(f"{prefix}/api/glatasks/oauth/callback?state=st-1&code=code-123", headers=headers)
    assert cb.status_code == 200
    body = await cb.get_data(as_text=True)
    assert f'content="2;url={expected_settings_url}"' in body
    assert f'href="{expected_settings_url}"' in body
