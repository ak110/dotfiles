from __future__ import annotations

import pathlib

import pytest
import quart

from agent_toolkit._atk import glatasks
from agent_toolkit._atk.serve import glatasks_routes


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
