"""委譲先の結果を、hookとHTTPの表示が投影するだけで受領にしないことを、委譲元の公開の操作でつないで確かめる。

起動はMCPツールの`start`、その応答はPreToolUse・PostToolUseのhookへ渡す。
表示は`atk serve`の委譲先一覧API、受領は`atk agents wait`を使う。
モデルのCLIは試験用の代役（`FakeBackend`）に置き換え、前の段の応答と公開された結果を次の段へ渡す。
pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config as serve_config
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._common import session_state
from agent_toolkit._hooks import agents_server_observations, posttooluse, pretooluse
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _conversation_records, _finish, _service, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _observe_start(tmp_path: pathlib.Path, tool_input: dict[str, Any], started: dict[str, Any], call: str) -> None:
    """委譲元のホストが`start`の前後に起動するPreToolUse・PostToolUseへ、公開の`start`応答を渡す。  pyfltr: allow-comment"""
    payload = {
        "session_id": "root-session",
        "tool_name": "mcp__plugin_agent-toolkit_agents_server__start",
        "tool_use_id": call,
        "transcript_path": str(tmp_path / "transcript.jsonl"),
        "cwd": str(tool_input["cwd"]),
        "tool_input": tool_input,
    }
    for hook, extra in ((pretooluse.main, {}), (posttooluse.main, {"tool_response": {"structuredContent": started}})):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert hook(json.dumps({**payload, **extra}, ensure_ascii=False)) == 0


async def _http_children(tmp_path: pathlib.Path) -> dict[str, dict[str, Any]]:
    """`atk serve`の委譲先一覧APIが返す行を、委譲先のsession_idで引けるようにする。  pyfltr: allow-comment"""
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
    return agents_server_observations.pending_session_ids(
        session_state.read_state("root-session"), "main", conversation_id="root-session"
    )


@pytest.mark.asyncio
async def test_wait_receives_result_that_hook_and_http_only_project(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """管理サービスが公開した結果を、hookとHTTPの表示は投影するだけで受領にせず、`atk agents wait`だけが本文を受け取る。

    2件を委譲して片方だけ終え、表示・待機・受領後の表示のどれもが終えた方と実行中の方を取り違えないことも確かめる。
    pyfltr: allow-comment
    """
    async with _service(tmp_path) as (manager, writer, _backend):
        manager_conversation.use(monkeypatch, manager)
        _conversation_records(monkeypatch, tmp_path)
        identifiers = []
        for index in range(2):
            tool_input = {"cwd": str(caller), "prompt": _REQUEST, "mode": "explore"}
            started = await mcp_tools.start(**tool_input)
            # 実CLIの委譲先と同じく、モデルの出力を観測した後のturnの終了を共有の登録へ公開させる。  pyfltr: allow-comment
            session = manager.sessions[started["session_id"]]
            session.model_output_observed = session.publish_registry = True
            _observe_start(tmp_path, tool_input, started, f"start-{index}")
            identifiers.append(started["session_id"])
        finished, running = identifiers
        assert _pending() == sorted(identifiers)

        await _finish(manager, writer, finished, "状態: completed\n結果: 先に終えた")
        projected = await _http_children(tmp_path)
        # HTTPの一覧は終えた方を未受領の結果として残し、実行中の方と区別する。本文は表示しない。  pyfltr: allow-comment
        assert projected[finished]["running"] is False and projected[running]["running"] is True
        assert projected[finished]["status"] == "completed", projected
        assert "先に終えた" not in json.dumps(projected, ensure_ascii=False)
        # 表示は受領ではない: hookの未観測は2件とも残る。  pyfltr: allow-comment
        assert _pending() == sorted(identifiers)

        # エージェント環境の待機と同じく、本文を保存先へ書いて案内させる。  pyfltr: allow-comment
        monkeypatch.setenv("AI_AGENT", "1")
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0, out
        assert f"本文開始: session_id={finished}\n" in out and "結果: 先に終えた" in out
        assert f"本文開始: session_id={running}\n" not in out and f"終了行: session_id={running} " not in out
        # 受領した方だけがhookの未観測とHTTPの未受領の一覧から外れ、実行中の方は両方に残る。  pyfltr: allow-comment
        assert _pending() == [running]
        assert set(await _http_children(tmp_path)) == {running}
