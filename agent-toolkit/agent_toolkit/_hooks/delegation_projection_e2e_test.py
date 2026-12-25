from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import agent_operations
from agent_toolkit._atk import serve_config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._common import session_activity
from agent_toolkit._hooks import agents_server_observations
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


async def _http_children(tmp_path: pathlib.Path) -> dict[str, dict[str, Any]]:
    root = tmp_path / "serve"
    root.mkdir(exist_ok=True)
    app = serve_app.create_app(
        root,
        serve_config.ServeConfig("127.0.0.1", 28766),
        serve_state.ServeState(root),
        agent_listing=atk.serve_agent_listing,
        plans_context=serve_plans.create_context(root=root / "plans", hostname="local-host"),
        sessions_context=serve_sessions.create_context(
            hostname="local-host", claude_home=tmp_path / "claude", codex_home=tmp_path / "codex"
        ),
    )
    response = await app.test_client().get("/api/agents/list")
    assert response.status_code == 200
    listing = await response.get_json()
    return {child["id"]: child for root_row in listing["roots"] for child in root_row["children"]}


def _pending() -> list[str]:
    return agents_server_observations.pending_agents("root-session")


@pytest.mark.asyncio
async def test_wait_receives_result_that_hook_and_http_only_project(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(session_activity, "living_root_session_ids", lambda: frozenset({"root-session"}))
    async with conversation(tmp_path, monkeypatch):
        place.release.set()
        finished = (await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        await ended(finished)
        place.release.clear()
        running = (await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        assert _pending() == sorted((finished, running))

        projected = await _http_children(tmp_path)
        assert projected[finished]["running"] is False and projected[running]["running"] is True
        assert projected[finished]["status"] == "completed", projected
        assert "状態: completed" not in json.dumps(projected, ensure_ascii=False)
        assert _pending() == sorted((finished, running))

        monkeypatch.setenv("AI_AGENT", "1")
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0, out
        assert f"本文開始: session_id={finished}\n" in out
        assert f"本文開始: session_id={running}\n" not in out and f"終了行: session_id={running} " not in out
        assert _pending() == [running]
        assert set(await _http_children(tmp_path)) == {running}
