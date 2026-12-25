from __future__ import annotations

import os
import pathlib
import sqlite3
import time
from typing import Any

import pytest

from agent_toolkit._common import agents_db, agents_db_reads, launch_tree
from agent_toolkit._testing.launch_records_support import add_agent


def _day(hour: int) -> str:
    return f"2026-10-06T{hour:02}:00:00+09:00"


def _tree(state: pathlib.Path) -> launch_tree.LaunchTree:
    tree = launch_tree.current(state)
    assert tree is not None
    return tree


@pytest.fixture(name="state")
def _state(tmp_path: pathlib.Path) -> pathlib.Path:
    add_agent(tmp_path, "a2-orchestrator", _day(1), "orchestrator-1", f"orchestrator-2@{_day(5)}", launcher="supervisor")
    add_agent(tmp_path, "a2-lane", _day(2), "lane-1", f"lane-2@{_day(6)}", f"lane-3@{_day(9)}", launcher="supervisor")
    return tmp_path


@pytest.mark.parametrize(
    ("created", "columns", "expected"),
    [
        (4, {"launcher": "supervisor", "rerun_caller": "a2-orchestrator"}, "orchestrator-1"),
        (7, {"launcher": "supervisor", "rerun_caller": "a2-orchestrator"}, "orchestrator-2"),
        (7, {"launcher": "supervisor", "rerun_caller": "orchestrator-2"}, "orchestrator-2"),
        (7, {"launcher": "supervisor", "rerun_caller": "pruned-orchestrator"}, "pruned-orchestrator"),
        (7, {"launcher": "supervisor", "rerun_caller": "a2-pruned"}, "supervisor"),
        (4, {"launcher": "lane-1", "parent_id": "a2-lane"}, "lane-1"),
        (7, {"launcher": "lane-2", "parent_id": "a2-lane"}, "lane-2"),
        (7, {"launcher": "a-program", "parent_id": "a2-lane"}, "lane-2"),
        (4, {"launcher": "lane-3", "parent_id": "a2-lane"}, "lane-1"),
        (1, {"launcher": "lane-2", "parent_id": "a2-lane"}, "lane-2"),
        (1, {"launcher": "a-program", "parent_id": "a2-lane"}, "lane-1"),
        (7, {"launcher": "supervisor"}, "supervisor"),
        (7, {"launcher": "supervisor", "closed": True}, "supervisor"),
    ],
    ids=[
        "orchestrator",
        "orchestrator-after-replacement",
        "orchestrator-by-conversation",
        "orchestrator-pruned",
        "orchestrator-agent-pruned",
        "before-replacement",
        "after-replacement",
        "started-by-a-program-in-the-conversation",
        "continued-by-a-later-conversation",
        "taken-over",
        "taken-over-through-a-program",
        "launched-by-a-person",
        "closed",
    ],
)
def test_agent_belongs_to_exactly_one_conversation(
    state: pathlib.Path, created: int, columns: dict[str, Any], expected: str
) -> None:
    add_agent(state, "a2-child", _day(created), "child-1", f"child-2@{_day(8)}", **columns)
    tree = _tree(state)
    everyone = {"supervisor", "pruned-orchestrator", "a-program", "child-1", "child-2"}
    everyone |= {f"orchestrator-{number}" for number in (1, 2)} | {f"lane-{number}" for number in (1, 2, 3)}
    holders = [name for name in sorted(everyone) if "a2-child" in {launched.agent_id for launched in tree.children(name)}]
    assert holders == [expected]
    child = next(launched for launched in tree.children(expected) if launched.agent_id == "a2-child")
    assert child.conversations == ("child-1", "child-2")
    assert (tree.parent("child-1"), tree.parent("child-2")) == (expected, expected)


def test_agent_taken_over_moves_to_the_new_owner(state: pathlib.Path) -> None:
    add_agent(state, "a2-child", _day(3), "child", launcher="person-1")
    path = agents_db.database_path(state)
    second = float(int(time.time()))
    os.utime(path, (second, second))
    assert _tree(state).parent("child") == "person-1"
    with agents_db.connect(state) as connection:
        taken = agents_db.take_over(
            connection, ["person-1"], owner_root="r", owner_writer="w", launcher="person-2", parent_id=None
        )
    assert taken == ["a2-child"]
    os.utime(path, (second, second))
    tree = _tree(state)
    assert tree.parent("child") == "person-2" and tree.children("person-1") == ()


def test_missing_and_unreadable_databases_are_unknown(tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture) -> None:
    assert launch_tree.current(tmp_path) is None
    assert not caplog.records and not agents_db.exists(tmp_path)
    path = agents_db.database_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("壊れたDB" * 100, encoding="utf-8")
    assert launch_tree.current(tmp_path) is None
    assert "担当のDBを読めない" in caplog.text


def test_unchanged_database_is_read_once(state: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _tree(state)
    monkeypatch.setattr(agents_db_reads, "launch_places", lambda _state: pytest.fail("変わらないDBを読み直した"))
    assert _tree(state) is first


def test_each_database_keeps_its_own_tree(state: pathlib.Path, tmp_path: pathlib.Path) -> None:
    add_agent(state, "a2-child", _day(3), "child", launcher="person-1")
    assert _tree(state).parent("child") == "person-1"
    other = tmp_path / "other"
    add_agent(other, "a2-child", _day(3), "child", launcher="person-2")
    assert _tree(other).parent("child") == "person-2"
    assert _tree(state).parent("child") == "person-1"


def test_a_withdrawn_replacement_returns_the_child_to_its_first_launcher(state: pathlib.Path) -> None:
    add_agent(state, "a2-child", _day(3), "child", launcher="supervisor", rerun_caller="person-1")

    def replace_caller(connection: sqlite3.Connection, name: str) -> None:
        connection.execute(
            "UPDATE agents SET caller=replace(caller, ?, ?) WHERE id='a2-child'", (_tree(state).parent("child"), name)
        )

    with agents_db.connect(state) as connection:
        with agents_db.transaction(connection):
            replace_caller(connection, "person-2")
            request = agents_db.insert_message(connection, "a2-child", "replace", {})
        assert _tree(state).parent("child") == "person-2"
        with agents_db.transaction(connection):
            replace_caller(connection, "person-3")
            connection.execute("UPDATE messages SET consumed_at='t' WHERE id=?", (request,))
            request = agents_db.insert_message(connection, "a2-child", "replace", {})
        assert _tree(state).parent("child") == "person-3", "取り消しと再依頼が続いても見分ける"
        with agents_db.transaction(connection):
            replace_caller(connection, "person-1")
            connection.execute("UPDATE messages SET consumed_at='t' WHERE id=?", (request,))
    assert _tree(state).parent("child") == "person-1"
