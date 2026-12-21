from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._agents_server import (
    codex_instructions,
    connection_kind,
    session_listing,
    session_state,
    shared_roots,
    state_resume,
    status_file,
)
from agent_toolkit._common import claude_connection, session_registry

_CONTRACT = pathlib.Path(__file__).resolve().parents[3] / "rust/claude-statusline/testdata/agents_server_state.json"


def test_session_names_follow_shared_examples() -> None:
    for engine, model, effort, fast_mode, connection, expected in json.loads(_CONTRACT.read_text("utf-8"))["session_names"]:
        row = {"label": "label", "engine": engine, "model": model, "effort": effort}
        row |= {key: value for key, value in (("fast_mode", fast_mode), ("connection", connection)) if value is not None}
        assert session_listing.session_name(row) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "recorded", "expected"),
    [
        ("claude", {"claude_connection": "payg"}, "payg"),
        ("claude", {"claude_connection": "credits", "confirmed_connection": "subscription"}, "credits"),
        ("claude", {"claude_connection": "subscription"}, "subscription"),
        ("claude", {"claude_connection": "inherit"}, "unknown"),
        ("claude", {"claude_connection": "inherit", "confirmed_connection": "subscription"}, "subscription"),
        ("claude", {"claude_connection": "api"}, "unknown"),
        ("claude", {}, "unknown"),
        ("agy", {"gemini_connection": "credits"}, "credits"),
        ("agy", {"gemini_connection": "payg"}, "payg"),
        ("agy", {}, "subscription"),
        ("codex", {"confirmed_connection": "payg"}, "payg"),
        ("codex", {"codex_model_provider": "removed"}, "unknown"),
        ("opencode", {}, "unknown"),
    ],
)
async def test_connection_reaches_status_file_registry_and_restored_rows(
    tmp_path: pathlib.Path, engine: str, recorded: dict[str, str], expected: str
) -> None:
    session = session_state.SessionState("session-1", str(tmp_path), engine=engine, model="model", announced=True)
    for name, value in recorded.items():
        setattr(session, name, value)
    writer = status_file.StatusFileWriter(
        {session.session_id: session}, shared_roots.StatusFileIdentity("root", "root.json", None), state_root=tmp_path
    )
    writer.activate()
    try:
        [saved] = json.loads(writer.path.read_text(encoding="utf-8"))["sessions"]
    finally:
        writer.deactivate()
    assert saved["connection"] == expected
    retained = state_resume.SessionResumeState.from_session(session)
    assert session_registry.connection_label(retained) == expected

    session_registry.publish(
        "session-1",
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine=engine,
        cwd=str(tmp_path),
        model="model",
        effort=None,
        model_type=None,
        launch_kind="delegate",
        turn_seq=1,
        gemini_connection=session.gemini_connection,
        claude_connection=session.claude_connection,
        confirmed_connection=session.confirmed_connection,
        codex_model_provider=session.codex_model_provider,
        state_root=tmp_path,
    )
    info = session_registry.resolve("session-1", state_root=tmp_path).resume_info
    assert info is not None
    assert session_registry.connection_label(info) == expected


@pytest.mark.parametrize(
    ("variables", "settings", "parent", "expected"),
    [
        ({}, {}, None, True),
        ({"ANTHROPIC_API_KEY": "dummy"}, {}, None, False),
        ({}, {"env": {"ANTHROPIC_BASE_URL": "https://example.invalid"}}, None, False),
        ({}, {"apiKeyHelper": "command"}, None, False),
        ({}, {}, '{"apiKeyHelper": "command"}', False),
        ({}, {}, '{"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}', False),
        ({}, {}, "missing-settings.json", False),
        ({}, None, None, False),
    ],
)
def test_inherited_claude_is_subscription_only_when_confirmed(
    tmp_path: pathlib.Path, variables: dict[str, str], settings: dict | None, parent: str | None, expected: bool
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".claude").mkdir()
    text = "{" if settings is None else json.dumps(settings)
    (tmp_path / ".claude" / "settings.json").write_text(text, encoding="utf-8")
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "dummy", **variables}
    if parent == "missing-settings.json":
        parent = str(tmp_path / parent)
    assert claude_connection.inherited_subscription(env, cwd=tmp_path, parent=parent) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "account", "expected"),
    [("openai", "chatgpt", "subscription"), ("openai", "apiKey", "unknown"), ("other", "chatgpt", "unknown")],
)
async def test_unmanaged_codex_is_subscription_only_with_chatgpt_login(
    tmp_path: pathlib.Path, provider: str, account: str, expected: str
) -> None:
    async def request(method: str, params: dict) -> dict:
        assert (method, params) == ("account/read", {"refreshToken": False})
        return {"account": {"type": account}}

    session = session_state.SessionState("session-1", str(tmp_path), engine="codex", codex_state_provider=provider)
    await connection_kind.confirm_codex(session, request)
    assert session_registry.connection_label(session) == expected


@pytest.mark.asyncio
async def test_login_query_failure_is_unknown() -> None:
    async def request(_method: str, _params: dict) -> dict:
        raise RuntimeError("応答なし")

    assert await codex_instructions.logged_in_payment(request, None) is None
