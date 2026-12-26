from __future__ import annotations

import contextlib
import json
import pathlib
import sqlite3
from collections.abc import Generator
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    codex_instructions,
    connection_kind,
    session_listing,
    session_state,
    shared_roots,
    state_resume,
)
from agent_toolkit._common import agents_db, agents_db_reads, claude_connection, session_layout, session_registry
from agent_toolkit._testing import legacy_registry, legacy_status_files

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
    writer = legacy_status_files.StatusFile(
        {session.session_id: session}, shared_roots.StatusFileIdentity("root", "root.json", None), state_root=tmp_path
    )
    writer.flush()
    [saved] = json.loads(writer.path.read_text(encoding="utf-8"))["sessions"]
    assert saved["connection"] == expected
    retained = state_resume.SessionResumeState.from_session(session)
    assert session_registry.connection_label(retained) == expected

    legacy_registry.publish(
        "session-1",
        state=legacy_registry.PublicationState.PENDING_RUNNING,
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


def _create_agent(connection: sqlite3.Connection, agent_id: str, *, root: str, started_at: str) -> dict[str, Any]:
    row = {"session_id": agent_id, "status": "running", "turn_seq": 1, "started_at": started_at}
    start = agents_db.create(
        connection,
        agent_id=agent_id,
        owner_root=root,
        owner_writer="root.json",
        launcher="launcher",
        parent_id=None,
        cwd="/work",
        caller={"environment": {}},
        plugin_root="/plugin",
        launch={"mode": "explore", "reply_awaited": False},
        row=row,
    )
    agents_db.answer(connection, start, {})
    return row


def _with_agents(roots: int) -> None:
    with agents_db.connect() as connection:
        for root in range(roots):
            session_layout.status_directory(f"root-{root}").mkdir(parents=True)
            for name in ("working", "unread", "settled", "noticed", "closed"):
                agent_id = f"a2-{name}-{root}"
                _create_agent(connection, agent_id, root=f"root-{root}", started_at=f"2026-12-25T00:00:0{root % 10}Z")
                if name == "working":
                    agents_db.update(connection, agent_id, state="active")
                    continue
                agents_db.finish_turn(
                    connection,
                    agent_id,
                    turn_seq=1,
                    row={"session_id": agent_id, "status": "completed", "turn_seq": 1},
                    result={"status": "completed"},
                    state="closed" if name == "closed" else "done",
                )
                if name in {"settled", "noticed"}:
                    agents_db.consume(connection, [row["id"] for row in agents_db.pending_reports(connection, [agent_id])])
                if name == "noticed":
                    connection.execute(
                        "INSERT INTO messages(agent_id, kind, body, created_at) VALUES(?,'notice','{}','2026')", (agent_id,)
                    )


def test_listing_shows_the_same_agents_whether_settled_ones_are_read() -> None:
    _with_agents(3)

    def listed(*, include_terminated: bool) -> dict[str, list[str]]:
        groups = session_listing.list_groups(human=True, root_session_id=None, include_terminated=include_terminated)
        return {root: sorted(str(row["session_id"]) for row in rows) for root, rows in groups}

    assert listed(include_terminated=False) == {f"root-{n}": [f"a2-unread-{n}", f"a2-working-{n}"] for n in range(3)}
    assert listed(include_terminated=True) == {
        f"root-{n}": [f"a2-{name}-{n}" for name in ("noticed", "settled", "unread", "working")] for n in range(3)
    }


def test_ended_agents_are_limited_to_the_newest_while_open_ones_stay() -> None:
    limit = session_listing.ENDED_LIMIT
    with agents_db.connect() as connection:
        session_layout.status_directory("root").mkdir(parents=True)
        for index in range(limit + 7):
            agent_id = f"a2-{index:02}"
            row = _create_agent(connection, agent_id, root="root", started_at=f"2026-12-25T00:{59 - index}:00Z")
            if index == 0:
                agents_db.update(connection, agent_id, state="active")
                continue
            row |= {"status": "completed", "finalized_at": f"2026-12-25T01:{index:02}:00Z"}
            agents_db.finish_turn(connection, agent_id, turn_seq=1, row=row, result={"status": "completed"})
            if index > 1:
                agents_db.consume(connection, [row["id"] for row in agents_db.pending_reports(connection, [agent_id])])

    groups = session_listing.list_groups(human=False, root_session_id="root", include_terminated=True)
    [(_, rows)], omitted = session_listing.limit_ended(session_listing.with_released(groups))
    assert sorted(row["session_id"] for row in rows) == ["a2-00", "a2-01", *(f"a2-{index:02}" for index in range(7, limit + 7))]
    assert omitted == 5
    [(_, rows)], dropped = session_listing.drop_oldest_ended([("root", rows)], 100)
    assert (sorted(row["session_id"] for row in rows), dropped) == (["a2-00", "a2-01"], limit)


def test_listing_connects_no_more_when_conversations_pile_up(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_agents(20)
    connections: list[object] = []
    connect = agents_db_reads.connect

    @contextlib.contextmanager
    def counted(*args: Any, **kwargs: Any) -> Generator[sqlite3.Connection]:
        connections.append(args)
        with connect(*args, **kwargs) as connection:
            yield connection

    monkeypatch.setattr(agents_db_reads, "connect", counted)
    session_listing.list_groups(human=True, root_session_id=None, include_terminated=False)
    assert len(connections) == 1
    connections.clear()
    released = [_release(index) for index in range(20)]
    [(_, rows)] = session_listing.with_released([("root", [])])
    assert sorted(row["session_id"] for row in rows) == released
    assert len(connections) == 1


def _release(index: int) -> str:
    session_id = f"0f3c3a52-7d4b-4a37-9f7e-6a3c2b1d{index:04x}"
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine="claude",
        claude_connection="subscription",
        cwd="/work",
        turn_seq=1,
        owner_root_session_id="root",
    )
    legacy_registry.release(session_id, reason="retention_expired")
    return session_id


@pytest.mark.parametrize("current", [True, False], ids=["current", "former"])
def test_released_record_of_an_adopted_agent_is_not_listed_twice(current: bool) -> None:
    adopted, other = _release(0), _release(1)
    with agents_db.connect() as connection:
        _create_agent(connection, "a2-one", root="root", started_at="2026-12-25T00:00:00Z")
        if current:
            connection.execute("UPDATE agents SET conv_id=? WHERE id='a2-one'", (adopted,))
        else:
            connection.execute("INSERT INTO conversations(conv_id, agent_id) VALUES(?, 'a2-one')", (adopted,))
    [(_, rows)] = session_listing.with_released([("root", [])])
    assert [row["session_id"] for row in rows] == [other]
