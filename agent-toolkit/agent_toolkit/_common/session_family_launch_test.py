from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._common import launch_tree, session_cost_records, session_cost_slim, session_family
from agent_toolkit._testing.launch_records_support import add_agent

_TIME = "2026-10-06T00:00:00Z"
_LAUNCHED = "2026-10-06T09:00:00+09:00"
_BACKGROUND = "Command running in background with ID: b1"
_START = "atk agents start --arguments-file /a.json"


def _after(seconds: int) -> str:
    return (datetime.datetime.fromisoformat(_TIME) + datetime.timedelta(seconds=seconds)).isoformat()


def _reply(agent_id: str) -> str:
    return json.dumps({"session_id": agent_id, "status": "running", "label": "l"}, indent=2)


def _claude(directory: pathlib.Path, name: str, *starts: tuple[str, str, bool]) -> pathlib.Path:
    def assistant(index: int, content: list[dict[str, Any]]) -> dict[str, Any]:
        usage = {"input_tokens": 1000, "output_tokens": 10}
        message = {"id": f"{name}-{index}", "model": "claude-opus-5-5", "usage": usage, "content": content}
        return {"type": "assistant", "timestamp": _TIME, "message": message}

    entries: list[dict[str, Any]] = [{"type": "user", "timestamp": _TIME, "message": {"content": "依頼"}}, assistant(0, [])]
    for index, (command, output, is_error) in enumerate(starts, 1):
        entries.append(
            assistant(index, [{"type": "tool_use", "id": f"c{index}", "name": "Bash", "input": {"command": command}}])
        )
        result = {"type": "tool_result", "tool_use_id": f"c{index}", "content": output, "is_error": is_error}
        entries.append({"type": "user", "timestamp": _TIME, "message": {"content": [result]}})
    return _save(directory / "claude" / "projects" / "repo" / f"{name}.jsonl", entries)


def _save(path: pathlib.Path, entries: list[dict[str, Any]]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    return path


def _estimate(root: pathlib.Path, path: pathlib.Path) -> session_cost_records.DetailCost:
    """縮約した記録と全行の記録から同じ結果が出ることも確かめる。 pyfltr: allow-comment(判断の理由)"""
    store = session_cost_slim.SlimRecordStore(root / "slim")
    results = []
    for loader in (session_family._load_records_checked, store.loader):
        records = loader(str(path)).records
        assert records is not None
        results.append(
            session_cost_records.estimate_detail_family(
                "claude",
                path,
                [record.entry for record in records],
                include_descendants=True,
                claude_home=root / "claude",
                codex_home=root / "codex",
                state_root=root / "state",
                record_loader=loader,
            )
        )
    assert results[0] == results[1]
    return results[0]


def _members(result: session_cost_records.DetailCost) -> list[str]:
    return [path.stem for path in result.members]


def test_family_follows_every_conversation_and_grandchild(tmp_path: pathlib.Path) -> None:
    state = tmp_path / "state"
    add_agent(state, "a2-child", _LAUNCHED, "child-1", "child-2@2026-10-06T12:00:00+09:00", launcher="parent")
    add_agent(state, "a2-grandchild", "2026-10-06T13:00:00+09:00", "grandchild", parent_id="a2-child", launcher="child-2")
    parent = _claude(tmp_path, "parent", (_START, _reply("a2-child"), False))
    for name in ("child-1", "child-2", "grandchild"):
        _claude(tmp_path, name)
    result = _estimate(tmp_path, parent)
    assert _members(result) == ["parent", "child-1", "child-2", "grandchild"]
    assert result.complete and not result.cost["incomplete"]


def test_agent_started_by_a_subagent_belongs_to_its_conversation(tmp_path: pathlib.Path) -> None:
    add_agent(tmp_path / "state", "a2-child", _LAUNCHED, "child", launcher="parent")
    parent = _claude(tmp_path, "parent")
    _claude(tmp_path, "child")
    subagent = parent.with_suffix("") / "subagents" / "agent-1.jsonl"
    subagent.parent.mkdir(parents=True)
    _claude(tmp_path, "agent-1", (_START, _reply("a2-child"), False)).rename(subagent)
    assert _members(_estimate(tmp_path, parent)) == ["parent", "agent-1", "child"]
    alone = _estimate(tmp_path, subagent)
    assert (_members(alone), alone.complete) == (["agent-1"], True)


def test_taken_over_agent_is_counted_only_by_the_new_owner(tmp_path: pathlib.Path) -> None:
    add_agent(tmp_path / "state", "a2-child", _LAUNCHED, "child", launcher="owner")
    first = _claude(tmp_path, "first", (_START, _reply("a2-child"), False), (_START, _reply("child"), False))
    owner = _claude(tmp_path, "owner")
    _claude(tmp_path, "child")
    before, after = _estimate(tmp_path, first), _estimate(tmp_path, owner)
    assert (_members(before), before.complete) == (["first"], True)
    assert (_members(after), after.complete) == (["owner", "child"], True)


@pytest.mark.parametrize("database", [False, True], ids=["no-database", "pruned"])
@pytest.mark.parametrize("output", [_reply("a2-gone"), "Command running in background with ID: b1"], ids=["id", "no-id"])
def test_launch_missing_from_the_database_makes_the_cost_incomplete(
    tmp_path: pathlib.Path, output: str, database: bool
) -> None:
    if database:
        add_agent(tmp_path / "state", "a2-other", _LAUNCHED, "other", launcher="someone")
    result = _estimate(tmp_path, _claude(tmp_path, "parent", (_START, output, False)))
    assert result.cost["incomplete"] and not result.complete
    assert result.reusable, "後から変わらない未解決のために、開くたびに算出し直す"


@pytest.mark.parametrize(
    ("starts", "agents", "complete"),
    [
        ([0], [5], True),
        ([0], [], False),
        ([0], [300], False),
        ([0], [-30], False),
        ([0, 10], [15], False),
        ([0, 10], [5, 15], True),
        ([0, 10], [15, 20], True),
    ],
    ids=["launched", "nobody", "much-later", "earlier", "one-for-two", "one-each", "both-after-the-second"],
)
def test_unidentified_launch_is_resolved_by_an_agent_started_right_after(
    tmp_path: pathlib.Path, starts: list[int], agents: list[int], complete: bool
) -> None:
    parent = _claude(tmp_path, "parent", *((_START, _BACKGROUND, False) for _ in starts))
    entries = [json.loads(line) for line in parent.read_text(encoding="utf-8").splitlines()]
    for index, second in enumerate(starts):
        entries[2 + index * 2]["timestamp"] = _after(second)
        entries[3 + index * 2]["timestamp"] = _after(second + 1)
    _save(parent, entries)
    add_agent(tmp_path / "state", "a2-unrelated", _after(5), "unrelated", launcher="someone")
    for index, second in enumerate(agents):
        add_agent(tmp_path / "state", f"a2-{index}", _after(second), f"child-{index}", launcher="parent")
        _claude(tmp_path, f"child-{index}")
    result = _estimate(tmp_path, parent)
    assert (len(result.members), result.complete) == (1 + len(agents), complete)


def test_identified_agent_does_not_resolve_another_launch(tmp_path: pathlib.Path) -> None:
    add_agent(tmp_path / "state", "a2-child", _LAUNCHED, "child", launcher="parent")
    _claude(tmp_path, "child")
    parent = _claude(tmp_path, "parent", (_START, _reply("a2-child"), False), (_START, _BACKGROUND, False))
    assert not _estimate(tmp_path, parent).complete


@pytest.mark.parametrize(
    ("status", "database", "complete"), [("failed", True, True), ("completed", True, False), ("failed", False, False)]
)
def test_failed_background_launch_is_not_missing(tmp_path: pathlib.Path, status: str, database: bool, complete: bool) -> None:
    parent = _claude(tmp_path, "parent", (_START, _BACKGROUND, False))
    entries = [json.loads(line) for line in parent.read_text(encoding="utf-8").splitlines()]
    notice = f"<task-notification>\n<tool-use-id>c1</tool-use-id>\n<status>{status}</status>\n</task-notification>"
    entries.append({"type": "queue-operation", "operation": "enqueue", "timestamp": _TIME, "content": notice})
    _save(parent, entries)
    if database:
        add_agent(tmp_path / "state", "a2-other", _LAUNCHED, "other", launcher="someone")
    assert _estimate(tmp_path, parent).complete is complete


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("reply", [None, {"request_id": "r1", "request_status": "pending"}], ids=["no-reply", "submitted"])
def test_continuing_a_known_agent_is_not_missing(tmp_path: pathlib.Path, reply: dict[str, str] | None, known: bool) -> None:
    command = """printf '{"handoff_from":"a2-previous"}' > /a.json; atk agents start-submit --arguments-file /a.json"""
    parent = _claude(tmp_path, "parent", (command, _BACKGROUND if reply is None else json.dumps(reply), False))
    add_agent(tmp_path / "state", "a2-previous" if known else "a2-other", "2026-10-05T09:00:00+09:00", "x", launcher="someone")
    assert _estimate(tmp_path, parent).complete is known


@pytest.mark.parametrize(
    ("command", "output", "is_error"),
    [
        (_START, "Exit code 1\n引数がない", True),
        (f"{_START} | head -5", "Error executing tool start: 委譲先は起動していない。", False),
        ("atk agents start --schema", "{}", False),
        ("grep -rn 'atk agents start' docs", "docs/a.md", False),
        ("cat > a.md <<'E'\natk agents start\nE", "", False),
    ],
    ids=["failed", "refused", "schema", "search", "heredoc"],
)
def test_commands_that_launch_nobody_stay_complete(tmp_path: pathlib.Path, command: str, output: str, is_error: bool) -> None:
    assert _estimate(tmp_path, _claude(tmp_path, "parent", (command, output, is_error))).complete


def test_conversation_id_in_an_older_reply_is_followed_without_the_database(tmp_path: pathlib.Path) -> None:
    sent = json.dumps({"delivery": "steered", "session_id": "someone-else"})
    parent = _claude(tmp_path, "parent", (f"atk agents send-message x; {_START}", f"{sent}\n{_reply('child')}", False))
    _claude(tmp_path, "child")
    result = _estimate(tmp_path, parent)
    assert (_members(result), result.complete) == (["parent", "child"], True)


@pytest.mark.parametrize(
    ("command", "output", "launched"),
    [
        ("atk agents start-submit --arguments-file /a.json", {"request_id": "r1", "request_status": "pending"}, "a2-r1"),
        (
            "atk agents start-status --arguments '{}'",
            {"request_id": "r1", "request_status": "started", "session_id": "a2-handed", "label": "l"},
            "a2-handed",
        ),
        ("atk agents start-submit --arguments-file /a.json > /dev/null", None, None),
        ("atk agents start-status --arguments '{}' > /dev/null", None, ""),
        ("atk agents start-submit x", {"request_id": "r1", "request_status": "failed"}, ""),
    ],
    ids=["submitted", "started", "submitted-without-reply", "status-without-reply", "failed"],
)
def test_submitted_launch_is_detected(
    tmp_path: pathlib.Path, command: str, output: dict[str, str] | None, launched: str | None
) -> None:
    parent = _claude(tmp_path, "parent", (command, "" if output is None else json.dumps(output), False))
    assert _estimate(tmp_path, parent).complete is (launched == "")
    if launched:
        add_agent(tmp_path / "state", launched, _LAUNCHED, "child", launcher="parent")
        _claude(tmp_path, "child")
        result = _estimate(tmp_path, parent)
        assert (_members(result), result.complete) == (["parent", "child"], True)


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("form", ["exec_command", "exec"])
def test_codex_shell_launch_is_detected(tmp_path: pathlib.Path, form: str, known: bool) -> None:
    call: dict[str, Any] = {"type": "function_call", "name": form, "call_id": "c", "arguments": json.dumps({"cmd": _START})}
    output = _reply("a2-child")
    if form == "exec":
        source = f"const r = await tools.exec_command({json.dumps({'cmd': _START})}); text(r)"
        call = {"type": "custom_tool_call", "name": form, "call_id": "c", "input": source}
        output = json.dumps({"output": output})
    path = _save(
        tmp_path / "codex" / "sessions" / "2026" / "10" / "06" / "rollout-2026-10-06T00-00-00-parent.jsonl",
        [
            {"type": "session_meta", "timestamp": _TIME, "payload": {"id": "parent"}},
            {"type": "response_item", "timestamp": _TIME, "payload": call},
            {
                "type": "response_item",
                "timestamp": _TIME,
                "payload": {"type": f"{call['type']}_output", "call_id": "c", "output": output},
            },
        ],
    )
    if known:
        add_agent(tmp_path / "state", "a2-child", _LAUNCHED, "child", launcher="parent")
        _claude(tmp_path, "child")
    result = _estimate(tmp_path, path)
    assert (len(result.members), result.complete) == ((2, True) if known else (1, False))


def test_boundary_leaves_out_later_agents_and_conversations(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    add_agent(state, "a2-early", _LAUNCHED, "early", launcher="parent")
    add_agent(state, "a2-late", "2026-10-07T00:00:00+09:00", "late", launcher="parent")
    paths = {name: _claude(tmp_path, name) for name in ("parent", "early", "late")}
    records = session_family._load_records_checked(str(paths["parent"])).records
    assert records is not None
    boundary = session_family._parse_timestamp("2026-10-06T06:00:00Z")
    family, unresolved = session_family._collect_records(
        str(paths["parent"]),
        records,
        boundary,
        session_resolver=lambda name: (paths[name], "claude"),
        launches=lambda: launch_tree.current(state),
    )
    assert [item.path.stem for item in family] == ["parent", "early"] and not unresolved


@pytest.mark.parametrize(
    ("second", "output", "complete"),
    [
        (_START, _reply("a2-second"), True),
        ("atk agents wait", "", True),
        (_START, "Error executing tool start: 満員のため、担当を起動していない", True),
        (_START, "", False),
    ],
    ids=["two-starts", "start-and-wait", "full", "unknown"],
)
def test_virtual_launches_recorded_when_the_repl_returns(
    tmp_path: pathlib.Path, second: str, output: str, complete: bool
) -> None:
    parent = _claude(tmp_path, "parent", (_START, "", False), (second, "", False))
    entries = [json.loads(line) for line in parent.read_text(encoding="utf-8").splitlines()]
    for entry in entries[2:]:
        entry.update(timestamp=_after(120), isVirtual=True)
    entries[3]["toolUseResult"] = {"stdout": _reply("a2-first")}
    entries[5]["toolUseResult"] = {"stdout": output}
    _save(parent, entries)
    children = ["first", "second"] if output == _reply("a2-second") else ["first"]
    for name in children:
        add_agent(tmp_path / "state", f"a2-{name}", _LAUNCHED, name, launcher="parent")
        _claude(tmp_path, name)
    result = _estimate(tmp_path, parent)
    assert (_members(result), result.complete) == (["parent", *children], complete)
