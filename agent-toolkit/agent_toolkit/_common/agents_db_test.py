from __future__ import annotations

import concurrent.futures
import functools
import pathlib
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from agent_toolkit._common import agents_db, session_launchers, session_registry


def _create(connection: sqlite3.Connection, agent_id: str = "a2-one") -> int:
    return agents_db.create(
        connection,
        agent_id=agent_id,
        owner_root="root",
        owner_writer="root.json",
        launcher="launcher",
        parent_id=None,
        cwd="/work",
        caller={"environment": {}},
        plugin_root="/plugin",
        launch={"mode": "explore", "reply_awaited": False},
        row={"turn_seq": 1},
    )


def test_replaced_conversation_still_belongs_to_the_same_agent(tmp_path: pathlib.Path) -> None:
    """交代の前の会話が押さえたWIと起動した子を、後任が自分のものとして扱える。  pyfltr: allow-comment"""
    with agents_db.connect(tmp_path) as connection:
        first = _create(connection)
        agents_db.update(connection, "a2-one", conv_id="before", opening=first)
        agents_db.update(connection, "a2-one", conv_id="after", opening=first + 1)
        assert agents_db.opening_request(connection, "a2-one") == first + 1
    for conversation in ("before", "after"):
        assert agents_db.seat(conversation, tmp_path) == "a2-one"
        assert agents_db.same_worker(conversation, tmp_path) == {"before", "after"}
        assert session_launchers.launcher_of(conversation, state_root=tmp_path) == "launcher"
        assert session_registry.resolve(conversation, state_root=tmp_path).state is session_registry.Resolution.MISSING
    assert agents_db.same_worker("stranger", tmp_path) == {"stranger"}


def test_result_is_created_once_per_turn(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        for _ in range(2):
            agents_db.finish_turn(connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
        reports = agents_db.pending_reports(connection, ["a2-one"])
        assert [row["kind"] for row in reports] == ["result"]
        agents_db.consume(connection, [reports[0]["id"]])
        assert agents_db.pending_reports(connection, ["a2-one"]) == []


def test_send_posted_while_turn_finishes_keeps_agent_runnable(tmp_path: pathlib.Path) -> None:
    """終わりの確定と追送がどちらの順でも、追送が残って次のrunnerの対象になる。  pyfltr: allow-comment"""
    with agents_db.connect(tmp_path) as connection:
        for agent_id, send_first in (("a2-before", True), ("a2-after", False)):
            start = _create(connection, agent_id)
            agents_db.answer(connection, start, {})
            if send_first:
                agents_db.post(connection, agent_id, "send", {"prompt": "続けて"})
            agents_db.finish_turn(connection, agent_id, turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
            assert (agent_id in {row["id"] for row in agents_db.runnable(connection, 0.0)}) is send_first
            if not send_first:
                agents_db.post(connection, agent_id, "send", {"prompt": "続けて"})
        assert {row["id"] for row in agents_db.runnable(connection, 0.0)} == {"a2-before", "a2-after"}


def test_opening_refused_by_close_is_not_reported_as_a_failure(tmp_path: pathlib.Path) -> None:
    """始まる前の担当を破棄した側へ、起動が失敗したと知らせない。  pyfltr: allow-comment"""
    with agents_db.connect(tmp_path) as connection:
        start = _create(connection)
        close = agents_db.post(connection, "a2-one", "close", {})
        assert close is not None
        agents_db.update(connection, "a2-one", state="closed", answers={close: {"status": "interrupted"}})
        assert agents_db.message(connection, start)["consumed_at"] is not None
        assert agents_db.pending_reports(connection, ["a2-one"]) == []


def test_same_delivery_is_posted_once(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        first = agents_db.post(connection, "a2-one", "send", {"prompt": "a"}, dedup_key="send:x")
        assert agents_db.post(connection, "a2-one", "send", {"prompt": "a"}, dedup_key="send:x") == first
        assert agents_db.post(connection, "a2-one", "send", {"prompt": "a"}, dedup_key="send:y") != first


def test_retry_time_delays_work_but_not_interrupt(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        agents_db.update(connection, "a2-one", retry_at=100.0)
        assert agents_db.runnable(connection, 50.0) == []
        assert [row["id"] for row in agents_db.runnable(connection, 100.0)] == ["a2-one"]
        agents_db.post(connection, "a2-one", "interrupt", {})
        assert [row["id"] for row in agents_db.runnable(connection, 50.0)] == ["a2-one"]


def test_done_agent_without_requests_is_not_run(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        start = _create(connection)
        assert agents_db.begin_run(connection, "a2-one", "run") is not None
        agents_db.answer(connection, start, {})
        agents_db.finish_turn(connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result=None)
        assert agents_db.begin_run(connection, "a2-one", "run2") is None
        assert agents_db.pending_reports(connection, ["a2-one"]) == []


def test_prune_removes_only_agents_finished_long_ago(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        for agent_id in ("a2-old", "a2-asked", "a2-new", "a2-open"):
            start = _create(connection, agent_id)
            if agent_id != "a2-open":
                agents_db.answer(connection, start, {})
                agents_db.finish_turn(connection, agent_id, turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
        agents_db.post(connection, "a2-asked", "send", {"prompt": "続けて"})
        connection.execute("UPDATE agents SET updated_at='2020-01-01T00:00:00+09:00' WHERE id<>'a2-new'")
        connection.execute("UPDATE agents SET conv_id=id")
        logs = {
            agent_id: agents_db.event_log_path(agent_id, "opencode", tmp_path) for agent_id in ("a2-old", "a2-asked", "a2-new")
        }
        for path in logs.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        agents_db.prune(connection, tmp_path)
        assert [agent_id for agent_id, path in logs.items() if path.exists()] == ["a2-asked", "a2-new"]
        assert {row["id"] for row in connection.execute("SELECT id FROM agents")} == {"a2-asked", "a2-new", "a2-open"}
        assert connection.execute("SELECT 1 FROM messages WHERE agent_id='a2-old'").fetchone() is None


def test_failed_transaction_leaves_no_change(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        with pytest.raises(sqlite3.IntegrityError):
            _create(connection)
        assert len(agents_db.open_requests(connection, "a2-one")) == 1


def test_lock_is_released_when_holder_is_killed(tmp_path: pathlib.Path) -> None:
    script = (
        "import pathlib, sys, time\n"
        "from agent_toolkit._common import agents_db\n"
        "with agents_db.hold('agent-x', pathlib.Path(sys.argv[1])) as handle:\n"
        "    print(handle is not None, flush=True)\n"
        "    time.sleep(60)\n"
    )
    with subprocess.Popen([sys.executable, "-c", script, str(tmp_path)], stdout=subprocess.PIPE, text=True) as process:
        assert process.stdout is not None
        try:
            assert process.stdout.readline().strip() == "True"
            assert agents_db.held("agent-x", tmp_path)
        finally:
            process.send_signal(signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)
            process.wait()
        assert not agents_db.held("agent-x", tmp_path)


def test_first_database_is_created_by_many_starts_at_once(tmp_path: pathlib.Path) -> None:
    def start(root: pathlib.Path, number: int) -> None:
        ready.wait()
        with agents_db.connect(root) as connection:
            _create(connection, f"a2-{number}")

    for attempt in range(10):
        ready = threading.Barrier(8)
        with concurrent.futures.ThreadPoolExecutor(8) as executor:
            list(executor.map(functools.partial(start, tmp_path / str(attempt)), range(8)))
        assert len(agents_db.rows(state_root=tmp_path / str(attempt))) == 8


@pytest.mark.parametrize("direct", [False, True])
def test_a_replacement_waiting_for_its_direct_runner_is_not_started_by_the_steward(
    tmp_path: pathlib.Path, direct: bool
) -> None:
    """頼んだ側が直接始めたrunnerがロックを待つ間だけ、常駐に始めさせない。  pyfltr: allow-comment"""
    with agents_db.connect(tmp_path) as connection:
        start = _create(connection)
        assert agents_db.begin_run(connection, "a2-one", "run") is not None
        agents_db.answer(connection, start, {})
        agents_db.insert_message(connection, "a2-one", "replace", {})
        if direct:
            agents_db.update(connection, "a2-one", retry_at=1.0)
        moment = time.time()
        agents_db.finish_turn(connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result=None)
        assert bool(agents_db.runnable(connection, moment + 5)) is not direct
        assert agents_db.runnable(connection, moment + agents_db.GIVE_WAY_SECONDS + 60)


def test_a_rerun_in_the_same_process_leaves_a_replacement_to_the_next_runner(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        start = _create(connection)
        agents_db.answer(connection, start, {})
        replacement = agents_db.insert_message(connection, "a2-one", "replace", {})
        assert agents_db.begin_run(connection, "a2-one", "run", reruns=True) is None
        begun = agents_db.begin_run(connection, "a2-one", "run")
        assert begun is not None and begun["newest_message"] == replacement
