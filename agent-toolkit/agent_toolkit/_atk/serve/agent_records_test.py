# pylint: disable=protected-access

import copy
import io
import json
import pathlib
import sys
import threading
import types
import typing

import pytest
import quart

from agent_toolkit._agents_server import session_listing
from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.serve import agent_records, agent_routes, session_watch, sessions_models
from agent_toolkit._testing import session_tree
from agent_toolkit._testing.serve_sessions_support import _load_remote_helper

_NEW_ID = "aaaaaaaa-0000-0000-0000-0000000000ff"


@pytest.mark.asyncio
async def test_agents_list_reuses_record_paths_until_the_record_set_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_home, codex_home = tmp_path / "claude", tmp_path / "codex"
    tree = session_tree.write_session_tree(claude_home, codex_home, tmp_path / "state")
    parent = tree.paths[session_tree.CLAUDE_PARENT_ID]
    ids = [session_tree.CODEX_CHILD_ID, session_tree.SUBAGENT_ID, _NEW_ID, "agent-sub2"]
    roots: list[dict[str, typing.Any]] = [
        {"id": session_tree.CLAUDE_PARENT_ID, "engine": "claude", "children": [{"id": item} for item in ids]}
    ]
    tracker = session_watch.RecordChangeTracker(
        [(claude_home / "projects", "claude"), (codex_home / "sessions", "codex"), (codex_home / "archived_sessions", "codex")],
        lambda _refresh, _records: None,
    )
    state = sessions_models.SessionsState()
    state.record_watch = session_watch.RecordWatch(tracker)
    context = sessions_models.SessionsContext("local", claude_home, codex_home, (), _unused_runner, state)
    app = quart.Quart(__name__)
    agent_routes.register_agent_routes(app, context, lambda _terminated: copy.deepcopy(roots))
    client = app.test_client()
    scans: list[pathlib.Path] = []
    original = session_record_format.claude_session_records

    def counting(home: pathlib.Path) -> typing.Iterator[pathlib.Path]:
        scans.append(home)
        return original(home)

    monkeypatch.setattr(session_record_format, "claude_session_records", counting)

    async def listed() -> dict[str, typing.Any]:
        response = await client.get("/api/agents/list")
        assert response.status_code == 200
        rows = _rows((await response.get_json())["roots"])
        expected = copy.deepcopy(roots)
        located = agent_records.locate_agent_records(claude_home, codex_home, agent_records.agent_ids(expected))
        scans.pop()
        for row in expected:
            for item in (row, *row["children"]):
                agent_routes._attach_record(item, located, "local", unavailable=False)
        assert rows == _rows(expected)
        return {ident: row["record"]["path"] for ident, row in rows.items() if "record" in row}

    first = await listed()
    assert set(first) == {session_tree.CLAUDE_PARENT_ID, session_tree.CODEX_CHILD_ID, session_tree.SUBAGENT_ID}
    for _ in range(3):
        assert await listed() == first
    assert len(scans) == 1

    with parent.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "user", "message": {"content": "追記"}}) + "\n")
    tracker.record_changed(parent)
    tracker.record_changed(parent)
    await listed()
    after_first_sight = len(scans)
    tracker.record_changed(parent)
    await listed()
    assert len(scans) == after_first_sight

    created = session_tree._codex(codex_home / "sessions", _NEW_ID, "2026-09-20T00:00:00Z", "新しい委譲先")
    tracker.record_changed(created)
    assert _NEW_ID in await listed()
    child = parent.with_suffix("") / "subagents" / "agent-sub2.jsonl"
    child.write_text(json.dumps({"type": "user", "message": {"content": "子"}}) + "\n", encoding="utf-8")
    tracker.record_changed(child)
    child.with_suffix(".meta.json").write_text(json.dumps({"spawnDepth": 1}), encoding="utf-8")
    tracker.record_changed(child.with_suffix(".meta.json"))
    assert "agent-sub2" in await listed()
    created.unlink()
    tracker.record_removed(created)
    assert _NEW_ID not in await listed()


def _rows(roots: list[dict[str, typing.Any]]) -> dict[str, dict[str, typing.Any]]:
    return {item["id"]: item for row in roots for item in (row, *row["children"])}


async def _unused_runner(_host: str, _op: str, _args: list[str]) -> str:
    raise AssertionError("ローカルの一覧でリモートを呼んだ")


@pytest.mark.parametrize("watched", [True, False])
def test_remote_helper_serve_mode_reuses_record_paths_until_the_record_set_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, watched: bool
) -> None:
    claude_home, codex_home = tmp_path / "claude", tmp_path / "codex"
    session_tree.write_session_tree(claude_home, codex_home, tmp_path / "state")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    roots = [
        {
            "id": session_tree.CLAUDE_PARENT_ID,
            "engine": "claude",
            "children": [{"id": session_tree.CODEX_CHILD_ID}, {"id": session_tree.SUBAGENT_ID}, {"id": _NEW_ID}],
        }
    ]
    monkeypatch.setattr(session_listing, "serve_agent_listing", lambda include_terminated: copy.deepcopy(roots))
    helper = _load_remote_helper()
    tracker = session_watch.RecordChangeTracker(
        [(claude_home / "projects", "claude"), (codex_home / "sessions", "codex")], lambda _refresh, _records: None
    )
    watch = types.SimpleNamespace(stop=lambda: None) if watched else None
    monkeypatch.setattr(helper, "_start_watch", lambda: (watch, tracker))
    scans: list[pathlib.Path] = []
    original = session_record_format.claude_session_records

    def counting(home: pathlib.Path) -> typing.Iterator[pathlib.Path]:
        scans.append(home)
        return original(home)

    monkeypatch.setattr(session_record_format, "claude_session_records", counting)
    answered = {index: threading.Event() for index in (1, 2, 3)}
    expected: dict[int, dict[str, typing.Any]] = {}

    class Output(io.StringIO):
        def write(self, text: str) -> int:
            for key, event in answered.items():
                if f'"id": {key},' in text:
                    event.set()
            return super().write(text)

    def located() -> dict[str, typing.Any]:
        result = agent_records.locate_agent_records(claude_home, codex_home, agent_records.agent_ids(roots))
        scans.pop()
        return result

    def requests() -> typing.Iterator[str]:
        for index in (1, 2):
            expected[index] = located()
            yield json.dumps({"id": index, "op": "agents-list"}) + "\n"
            assert answered[index].wait(timeout=30)
        created = session_tree._codex(codex_home / "sessions", _NEW_ID, "2026-09-20T00:00:00Z", "新しい委譲先")
        tracker.record_changed(created)
        expected[3] = located()
        yield json.dumps({"id": 3, "op": "agents-list"}) + "\n"

    output = Output()
    monkeypatch.setattr(sys, "stdin", requests())
    monkeypatch.setattr(sys, "stdout", output)

    assert helper._serve() == 0

    responses = {item["id"]: item for item in map(json.loads, output.getvalue().splitlines()) if item.get("type") == "response"}
    assert {index: responses[index]["records"] for index in (1, 2, 3)} == expected
    assert _NEW_ID not in expected[1] and _NEW_ID in expected[3]
    assert len(scans) == (2 if watched else 3)
