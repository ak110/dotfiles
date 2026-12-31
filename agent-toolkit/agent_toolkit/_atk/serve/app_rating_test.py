import pathlib
from unittest import mock

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state, wi_operations
from agent_toolkit._testing.serve_app_support import _fixed_path
from agent_toolkit._testing.serve_support import _disable_wi_git, _session_review_awi


@pytest.mark.asyncio
async def test_rate_api_saves_and_refuses_unknown_values(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_wi_git(monkeypatch)
    path = _fixed_path(tmp_path, "awi.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    original = _session_review_awi("本文\n")
    path.write_text(original, encoding="utf-8")
    client = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path)).test_client()

    for payload in ({"rating": "great"}, {"rating": ["good"]}, {}):
        response = await client.post("/api/entries/rate", json={"filename": "awi.md", **payload})
        assert response.status_code == 400
        assert path.read_text(encoding="utf-8") == original
    missing = await client.post("/api/entries/rate", json={"filename": "none.md", "rating": "good"})
    assert missing.status_code == 404

    with monkeypatch.context() as patch:
        patch.setattr(wi_operations.Operations, "detail", mock.Mock(side_effect=PermissionError("Gitの受信中")))
        response = await client.post("/api/entries/rate", json={"filename": "awi.md", "rating": "bad"})
        assert response.status_code == 200
        assert (await response.get_json())["entry"]["rating"] == "bad"

    for rating in ("good", None):
        response = await client.post("/api/entries/rate", json={"filename": "awi.md", "rating": rating})
        assert response.status_code == 200
        entry = (await response.get_json())["entry"]
        assert (entry["ratable"], entry["rating"]) == (True, rating)
