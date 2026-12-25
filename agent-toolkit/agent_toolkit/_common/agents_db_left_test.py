"""親が終わった後に誰が処置するかを決める4つの一覧が、担当の終わり方ごとに同じ判定を使うことを確かめる。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import sqlite3

import pytest

from agent_toolkit._common import agents_db

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_PARENT = "a2-parent"
_CHILD = "a2-child"
_REQUEST = "child"
_ERROR = {"error": {"message": "起動を拒否した"}}
_DONE = {"turn_seq": 1, "status": "completed", "label": "子"}


def _create(connection: sqlite3.Connection, agent_id: str, parent: str | None, *, reply_awaited: bool = False) -> int:
    return agents_db.create(
        connection,
        agent_id=agent_id,
        owner_root="root",
        owner_writer="root.json",
        launcher="root",
        parent_id=parent,
        cwd="/",
        caller={},
        plugin_root="/",
        launch={"reply_awaited": reply_awaited},
        row={"turn_seq": 1, "status": "starting", "label": "子"},
        steward_after=float("inf"),
    )


def _end(connection: sqlite3.Connection, how: str) -> None:
    start = _create(connection, _CHILD, _PARENT, reply_awaited=how == "awaited-refused")
    if how == "stopped-while-starting":
        agents_db.post(connection, _CHILD, "interrupt", {"stop": True})
    if how in {"refused", "awaited-refused", "stopped-while-starting"}:
        agents_db.update(connection, _CHILD, state="closed", answers={start: _ERROR})
    elif how == "crashed":
        agents_db.finish_turn(connection, _CHILD, turn_seq=2, row=_DONE, result={"status": "failed"}, answers={start: _ERROR})
    elif how == "completed":
        agents_db.finish_turn(
            connection, _CHILD, turn_seq=1, row=_DONE, result={"status": "completed"}, answers={start: {"session_id": _CHILD}}
        )


def _then(connection: sqlite3.Connection, after: str) -> None:
    if after == "waited":
        agents_db.consume(connection, [row["id"] for row in agents_db.pending_reports(connection, [_CHILD])])
    elif after in {"asked-by-launcher", "asked-by-another"}:
        launcher = _PARENT if after == "asked-by-launcher" else "a2-another"
        agents_db.receive_failed_opening(connection, _REQUEST, launcher)
    elif after == "discarded" and (request := agents_db.post(connection, _CHILD, "close", {})) is not None:
        agents_db.update(connection, _CHILD, state="closed", answers={request: {"status": "interrupted"}})


_LEFT = {"上流への案内", "親が終わった担当", "引き取り"}
_FAILED = _LEFT | {"失敗した起動"}
_OPEN = {"引き取り"}
_NONE: set[str] = set()


@pytest.mark.parametrize(
    ("how", "after", "shown"),
    [
        ("starting", "unread", _LEFT),
        ("refused", "unread", _FAILED),
        ("refused", "waited", _NONE),
        ("refused", "asked-by-launcher", _NONE),
        ("refused", "asked-by-another", _FAILED),
        ("refused", "discarded", _FAILED),
        ("awaited-refused", "unread", _NONE),
        ("stopped-while-starting", "unread", _NONE),
        ("crashed", "unread", _LEFT),
        ("crashed", "waited", _OPEN),
        ("crashed", "asked-by-launcher", _LEFT),
        ("crashed", "discarded", _NONE),
        ("completed", "unread", _LEFT),
        ("completed", "waited", _OPEN),
        ("completed", "discarded", _NONE),
    ],
)
def test_every_list_shows_the_same_agents_left_by_an_ended_parent(how: str, after: str, shown: set[str]) -> None:
    with agents_db.connect() as connection:
        parent = _create(connection, _PARENT, None)
        agents_db.finish_turn(
            connection, _PARENT, turn_seq=1, row=_DONE, result=None, answers={parent: {"session_id": _PARENT}}
        )
        _end(connection, how)
        _then(connection, after)
        adopted = [row["id"] for row in agents_db.launched_by(connection, [_PARENT])]
    lists = {
        "上流への案内": [row["session_id"] for row in agents_db.unsettled_children(_PARENT)],
        "親が終わった担当": list(agents_db.parents_ended()),
        "失敗した起動": [row["session_id"] for row in agents_db.orphaned_failures("root")],
        "引き取り": adopted,
    }
    assert {name for name, found in lists.items() if found == [_CHILD]} == shown
    assert all(found == [] for name, found in lists.items() if name not in shown)
