import json
import os
import pathlib
import typing

import pytest

from agent_toolkit._common import session_cost_records, session_cost_slim, session_record_paths
from agent_toolkit._common import session_family as family
from agent_toolkit._testing import session_tree

_MODEL = "claude-opus-5-5"


def _append(path: pathlib.Path, *records: dict[str, typing.Any]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        for record in records:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def _usage(message_id: str, tokens: int, *, tool_use: dict[str, typing.Any] | None = None) -> dict[str, typing.Any]:
    content: list[dict[str, typing.Any]] = [{"type": "text", "text": "応答" * 50}]
    if tool_use is not None:
        content.append(tool_use)
    return {
        "type": "assistant",
        "timestamp": "2026-09-10T00:00:05Z",
        "message": {
            "id": message_id,
            "model": _MODEL,
            "usage": {"input_tokens": tokens, "output_tokens": 10},
            "content": content,
        },
    }


def _homes(tmp_path: pathlib.Path) -> dict[str, pathlib.Path]:
    return {"claude_home": tmp_path / "claude", "codex_home": tmp_path / "codex", "state_root": tmp_path / "state"}


def _full(path: pathlib.Path, homes: dict[str, pathlib.Path]) -> session_cost_records.DetailCost:
    loaded = family._load_records_checked(str(path))
    assert loaded.records is not None
    return session_cost_records.estimate_detail_family(
        "claude",
        path,
        [record.entry for record in loaded.records],
        include_descendants=True,
        claude_home=homes["claude_home"],
        codex_home=homes["codex_home"],
        state_root=homes["state_root"],
    )


def _slim(
    path: pathlib.Path, homes: dict[str, pathlib.Path], store: session_cost_slim.SlimRecordStore
) -> session_cost_records.DetailCost:
    records = store.records(str(path))
    assert records is not None
    return session_cost_records.estimate_detail_family(
        "claude",
        path,
        [record.entry for record in records],
        include_descendants=True,
        claude_home=homes["claude_home"],
        codex_home=homes["codex_home"],
        state_root=homes["state_root"],
        record_loader=store.loader,
        located=store.located,
    )


def _same(left: session_cost_records.DetailCost, right: session_cost_records.DetailCost) -> None:
    assert left.cost == right.cost
    assert left.members == right.members
    assert left.complete == right.complete


@pytest.fixture(name="tree")
def _tree(tmp_path: pathlib.Path) -> session_tree.SessionTree:
    tree = session_tree.write_session_tree(tmp_path / "claude", tmp_path / "codex", tmp_path / "state")
    parent = tree.paths[session_tree.CLAUDE_PARENT_ID]
    _append(
        parent,
        _usage("msg-1", 1000),
        {"type": "attachment", "timestamp": "2026-09-10T00:00:06Z", "content": "<task-notification>無関係</task-notification>"},
        session_tree.cost_state(0.5, "2026-09-10T00:00:00Z"),
        _usage("msg-2", 2000),
    )
    _append(tree.paths[session_tree.SUBAGENT_ID], _usage("sub-1", 300))
    _append(
        tree.paths[session_tree.CODEX_CHILD_ID],
        {"type": "turn_context", "payload": {"model": "gpt-5.5", "cwd": "/work", "instructions": "長い指示" * 100}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 500, "cached_input_tokens": 100, "output_tokens": 20},
                    "total_token_usage": {"total_tokens": 520},
                    "model_context_window": 400000,
                },
            },
        },
        {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CommandExecution", "output": "x" * 500}}},
    )
    return tree


def test_slim_family_cost_matches_full_parse(tmp_path: pathlib.Path, tree: session_tree.SessionTree) -> None:
    homes = _homes(tmp_path)
    parent = tree.paths[session_tree.CLAUDE_PARENT_ID]
    store = session_cost_slim.SlimRecordStore(tmp_path / "slim")
    expected = _full(parent, homes)
    assert len(expected.members) == 4
    _same(_slim(parent, homes, store), expected)
    child = store.records(str(tree.paths[session_tree.CODEX_CHILD_ID]))
    assert child is not None
    kinds = [(record.entry.get("type"), record.entry.get("payload", {}).get("type")) for record in child]
    assert ("event_msg", "item_completed") not in kinds
    turn = next(record.entry for record in child if record.entry.get("type") == "turn_context")
    assert turn["payload"] == {"model": "gpt-5.5"}


def test_growing_parent_is_priced_without_listing_all_records_again(
    tmp_path: pathlib.Path, tree: session_tree.SessionTree, monkeypatch: pytest.MonkeyPatch
) -> None:
    homes = _homes(tmp_path)
    parent = tree.paths[session_tree.CLAUDE_PARENT_ID]
    store = session_cost_slim.SlimRecordStore(tmp_path / "slim")
    find = session_record_paths.RecordLocator.find
    searched: list[str] = []
    monkeypatch.setattr(
        session_record_paths.RecordLocator,
        "find",
        lambda self, session_id: searched.append(session_id) or find(self, session_id),
    )
    _slim(parent, homes, store)
    assert session_tree.CODEX_CHILD_ID in searched
    searched.clear()
    _append(parent, _usage("msg-3", 100))
    grown = _slim(parent, homes, store)
    assert not searched
    _same(grown, _full(parent, homes))

    child = tree.paths[session_tree.CODEX_CHILD_ID]
    archived = homes["codex_home"] / "archived_sessions" / child.name
    archived.parent.mkdir(exist_ok=True)
    child.rename(archived)
    moved = _slim(parent, homes, store)
    assert archived in moved.members
    _same(moved, _full(parent, homes))


def test_slim_keeps_cutoff_across_restart(tmp_path: pathlib.Path, tree: session_tree.SessionTree) -> None:
    homes = _homes(tmp_path)
    parent = tree.paths[session_tree.CLAUDE_PARENT_ID]
    _append(parent, {"type": "system", "timestamp": "2026-09-10T00:00:09Z"})
    _append(tree.paths[session_tree.SUBAGENT_ID], {**_usage("late", 300), "timestamp": "2026-09-10T00:00:08Z"})
    directory = tmp_path / "slim"
    _slim(parent, homes, session_cost_slim.SlimRecordStore(directory))
    _append(parent, session_tree.cost_state(1, "2026-09-10T00:00:00Z"))
    expected = _full(parent, homes)
    assert expected.cost["breakdown"]["claude_subagents"]["estimated_usd"] == 0
    _same(_slim(parent, homes, session_cost_slim.SlimRecordStore(directory)), expected)


def test_appended_lines_are_parsed_incrementally(
    tmp_path: pathlib.Path, tree: session_tree.SessionTree, monkeypatch: pytest.MonkeyPatch
) -> None:
    homes = _homes(tmp_path)
    parent = tree.paths[session_tree.CLAUDE_PARENT_ID]
    store = session_cost_slim.SlimRecordStore(tmp_path / "slim")
    _slim(parent, homes, store)
    _append(
        parent,
        _usage(
            "msg-3", 4000, tool_use={"type": "tool_use", "id": "call-late", "name": "mcp__agents_server__start", "input": {}}
        ),
        {
            "type": "user",
            "timestamp": "2026-09-10T00:00:08Z",
            "toolUseResult": {"session_id": session_tree.CLAUDE_CHILD_ID},
            "message": {"content": [{"type": "tool_result", "tool_use_id": "call-late", "content": "起動"}]},
        },
    )
    sliced: list[bytes] = []
    original = session_cost_slim._slim_entry

    def counting(raw: bytes, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        sliced.append(raw)
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(session_cost_slim, "_slim_entry", counting)
    result = _slim(parent, homes, store)
    monkeypatch.setattr(session_cost_slim, "_slim_entry", original)

    child_lines = tree.paths[session_tree.CLAUDE_CHILD_ID].read_bytes().splitlines()
    assert sliced == parent.read_bytes().splitlines()[-2:] + child_lines
    expected = _full(parent, homes)
    assert tree.paths[session_tree.CLAUDE_CHILD_ID] in expected.members
    _same(result, expected)


def test_saved_slim_records_are_reused_after_restart(
    tmp_path: pathlib.Path, tree: session_tree.SessionTree, monkeypatch: pytest.MonkeyPatch
) -> None:
    homes = _homes(tmp_path)
    parent = tree.paths[session_tree.CLAUDE_PARENT_ID]
    expected = _slim(parent, homes, session_cost_slim.SlimRecordStore(tmp_path / "slim"))

    def unexpected(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        raise AssertionError("保存した縮約記録を使わずに記録を解析し直した")

    monkeypatch.setattr(session_cost_slim.SlimRecordStore, "_extend", unexpected)
    _same(_slim(parent, homes, session_cost_slim.SlimRecordStore(tmp_path / "slim")), expected)


def test_rewritten_record_is_rebuilt(tmp_path: pathlib.Path, tree: session_tree.SessionTree) -> None:
    homes = _homes(tmp_path)
    parent = tree.paths[session_tree.CLAUDE_PARENT_ID]
    store = session_cost_slim.SlimRecordStore(tmp_path / "slim")
    _slim(parent, homes, store)
    text = parent.read_text(encoding="utf-8")
    stamp = parent.stat().st_mtime_ns
    parent.write_text(text.replace('"input_tokens": 2000', '"input_tokens": 9000'), encoding="utf-8")
    os.utime(parent, ns=(stamp + 1_000_000_000, stamp + 1_000_000_000))
    _same(_slim(parent, homes, store), _full(parent, homes))
    parent.write_text("".join(text.splitlines(keepends=True)[:3]), encoding="utf-8")
    _same(_slim(parent, homes, store), _full(parent, homes))


@pytest.mark.parametrize("tail", ['{"type": "assistant", "message"', "not json\n"])
def test_record_with_partial_or_broken_line_is_read_in_full(
    tmp_path: pathlib.Path, tree: session_tree.SessionTree, tail: str
) -> None:
    child = tree.paths[session_tree.CODEX_CHILD_ID]
    with child.open("a", encoding="utf-8") as stream:
        stream.write(tail)
    store = session_cost_slim.SlimRecordStore(tmp_path / "slim")
    assert store.records(str(child)) is None
    assert store.loader(str(child)) == family._load_records_checked(str(child))


def test_prune_removes_oldest_files_over_limit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "slim"
    directory.mkdir()
    for index in range(5):
        file = directory / f"{index}.json.z"
        file.write_bytes(b"x")
        os.utime(file, ns=(index * 1_000_000_000, index * 1_000_000_000))
    monkeypatch.setattr(session_cost_slim, "_MAX_FILES", 3)
    session_cost_slim.SlimRecordStore(directory).prune()
    assert sorted(path.name for path in directory.iterdir()) == ["2.json.z", "3.json.z", "4.json.z"]
