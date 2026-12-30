from __future__ import annotations

import concurrent.futures
import contextlib
import functools
import json
import pathlib
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from typing import IO, Any

import pytest

from agent_toolkit._common import (
    agents_capacity,
    agents_db,
    agents_db_reads,
    agents_db_storage,
    agents_replacement,
    file_lock,
    session_launchers,
    session_registry,
    status_reader,
    storage_locations,
)
from agent_toolkit._testing.agents_server_fixtures import synced_connect


def _create(connection: sqlite3.Connection, agent_id: str = "a2-one", steward_delay: float | None = None) -> int:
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
        steward_delay=steward_delay,
    )


def test_replaced_conversation_still_belongs_to_the_same_agent(tmp_path: pathlib.Path) -> None:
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


def _family(connection: sqlite3.Connection, parents: dict[str, str | None]) -> None:
    for agent_id, parent in parents.items():
        _create(connection, agent_id)
        connection.execute("UPDATE agents SET parent_id=?, state='done' WHERE id=?", (parent, agent_id))
        connection.execute("UPDATE messages SET response='{}' WHERE agent_id=?", (agent_id,))


def _take(connection: sqlite3.Connection, former: str, successor: str) -> list[str] | None:
    return agents_db.take_over(
        connection, [former], owner_root="root", owner_writer="next.json", launcher="next", parent_id=successor
    )


def test_an_agent_that_resumed_after_the_check_keeps_its_children(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        _family(connection, {"a2-former": None, "a2-next": None, "a2-child": "a2-former"})
        assert session_registry.resolve("a2-former", state_root=tmp_path).phase is session_registry.Phase.ENDED
        agents_db.post(connection, "a2-former", "send", {"prompt": "続けて"})
        assert _take(connection, "a2-former", "a2-next") is None
        assert [row["id"] for row in agents_db.children(connection, "a2-former")] == ["a2-child"]


def test_a_successor_never_becomes_its_own_ancestor(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        _family(connection, {"a2-former": None, "a2-middle": "a2-former", "a2-next": "a2-middle", "a2-child": "a2-former"})
        assert _take(connection, "a2-former", "a2-next") == ["a2-child"]
        assert [row["id"] for row in agents_db.children(connection, "a2-next")] == ["a2-child"]
        assert [row["id"] for row in agents_db.children(connection, "a2-former")] == ["a2-middle"]


def test_result_is_created_once_per_turn(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        for _ in range(2):
            agents_db.finish_turn(connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
        reports = agents_db.pending_reports(connection, ["a2-one"])
        assert [row["kind"] for row in reports] == ["result"]
        agents_db.consume(connection, [reports[0]["id"]])
        assert agents_db.pending_reports(connection, ["a2-one"]) == []


@pytest.mark.parametrize("kind", agents_db.REQUESTS)
def test_done_agent_with_request_is_runnable(tmp_path, kind):
    with agents_db.connect(tmp_path) as connection:
        start = _create(connection)
        agents_db.answer(connection, start, {})
        agents_db.finish_turn(connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
        posted = time.time()
        agents_db.post(connection, "a2-one", kind, {}, steward_delay=100)
        assert bool(agents_db.runnable(connection, posted + 50)) is (kind in ("interrupt", "close"))
        assert [row["id"] for row in agents_db.runnable(connection, time.time() + 100)] == ["a2-one"]


@pytest.mark.parametrize("operation", ["create", "post", "replace"])
def test_direct_launch_grace_starts_when_the_write_turn_comes(tmp_path, monkeypatch, operation):
    transaction = agents_db.transaction
    clock = [1000.0]

    @contextlib.contextmanager
    def delayed(connection):
        with transaction(connection):
            clock[0] += 250
            yield connection

    with agents_db.connect(tmp_path) as connection:
        if operation != "create":
            agents_db.answer(connection, _create(connection), {})
            agents_db.finish_turn(connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
        monkeypatch.setattr(agents_db, "transaction", delayed)
        monkeypatch.setattr(agents_db.time, "time", lambda: clock[0])
        if operation == "create":
            _create(connection, steward_delay=10)
        elif operation == "post":
            agents_db.post(connection, "a2-one", "send", {}, steward_delay=10)
        else:
            request = functools.partial(agents_replacement.request_replacement, connection, "a2-one", {}, caller=None)
            assert request(
                owner_root="root", owner_writer="r", launcher=None, parent_id=None, plugin_root="/", steward_delay=10
            )
        assert agents_db.runnable(connection, clock[0] + 9) == []
        assert len(agents_db.runnable(connection, clock[0] + 10)) == 1


@pytest.mark.parametrize("first", ["send", "effort"])
def test_effort_and_send_preserve_direct_launch_grace(tmp_path, first):
    with agents_db.connect(tmp_path) as connection:
        start = _create(connection)
        agents_db.answer(connection, start, {})
        agents_db.finish_turn(connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
        for kind in (first, "send" if first == "effort" else "effort"):
            agents_db.post(connection, "a2-one", kind, {}, steward_delay=1200 if kind == "send" else 10)
        assert not agents_db.runnable(connection, time.time() + 600)
        assert [row["id"] for row in agents_db.runnable(connection, time.time() + 1200)] == ["a2-one"]


def test_send_posted_while_turn_finishes_keeps_agent_runnable(tmp_path: pathlib.Path) -> None:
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
        connection.executemany(
            "INSERT INTO conversations(conv_id, agent_id) VALUES(?,?)",
            [("replaced", "a2-old"), ("a2-old", "a2-old"), ("kept", "a2-new"), ("a2-new", "a2-new")],
        )
        logs = {
            conversation: agents_db.event_log_path(conversation, engine, tmp_path)
            for engine, names in {"opencode": ("a2-old", "a2-asked", "a2-new"), "agy": ("replaced", "kept")}.items()
            for conversation in names
        }
        for path in logs.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        agents_db.prune(connection, tmp_path)
        assert [agent_id for agent_id, path in logs.items() if path.exists()] == ["a2-asked", "a2-new", "kept"]
        assert {row["id"] for row in connection.execute("SELECT id FROM agents")} == {"a2-asked", "a2-new", "a2-open"}
        assert connection.execute("SELECT 1 FROM messages WHERE agent_id='a2-old'").fetchone() is None


_OTHER: dict[str, Any] = {
    "owner_root": "other",
    "owner_writer": "other.json",
    "launcher": "other",
    "parent_id": "a2-parent",
    "plugin_root": "/next",
}


@pytest.mark.parametrize("work", ["process-wi", "user-reply", "process-loop-audit"])
@pytest.mark.parametrize(
    ("fresh", "parent"),
    [(False, {}), (False, {"AGENT_TOOLKIT_WI_SOURCE": "process-loop"}), (True, {"AGENT_TOOLKIT_WI_SOURCE": "process-loop"})],
)
def test_handoff_keeps_the_workers_wi_source(tmp_path: pathlib.Path, work: str, fresh: bool, parent: dict[str, str]) -> None:
    with agents_db.connect(tmp_path) as connection:
        agents_db.answer(connection, _create(connection), {})
        agents_db.update(
            connection, "a2-one", state="done", conv_id="before", caller={"environment": {"AGENT_TOOLKIT_WI_SOURCE": work}}
        )
        request = agents_replacement.request_replacement(
            connection, "a2-one", {}, caller={"environment": parent}, fresh=fresh, **_OTHER
        )
        assert request is not None
        selected = agents_db.agent(connection, "a2-one")
        assert selected is not None
        environment = json.loads(selected["caller"])["environment"]
        assert environment.get("AGENT_TOOLKIT_WI_SOURCE") == ("process-loop" if fresh else work)


def _handed_over(connection: sqlite3.Connection, request_id: str, *, awaited: bool = False) -> int:
    agents_db.answer(connection, _create(connection), {})
    agents_db.update(connection, "a2-one", state="done", conv_id="before", resume={})
    message_id = agents_replacement.request_replacement(
        connection, "a2-one", {"reply_awaited": awaited}, caller={"environment": {}}, request_id=request_id, **_OTHER
    )
    assert message_id is not None
    return message_id


def _placed(connection: sqlite3.Connection, agent_id: str = "a2-one") -> dict[str, str | None]:
    selected = agents_db.agent(connection, agent_id)
    assert selected is not None
    return {name: selected[name] for name in (*_OTHER, "cwd")}


@pytest.mark.parametrize("awaited", [False, True])
def test_a_refused_replacement_returns_the_agent_and_tells_the_requester(tmp_path: pathlib.Path, awaited: bool) -> None:
    with agents_db.connect(tmp_path) as connection:
        before = {**_OTHER, "owner_root": "root", "owner_writer": "root.json", "launcher": "launcher", "parent_id": None}
        before |= {"plugin_root": "/plugin", "cwd": "/work"}
        message_id = _handed_over(connection, "request", awaited=awaited)
        assert _placed(connection) == {**_OTHER, "cwd": "/work"}
        agents_db.update(connection, "a2-one", cwd="/moved")
        agents_db.answer(connection, message_id, {"error": {"message": "始められない"}})
        assert _placed(connection) == before
        assert agents_db.awaited_agents("root", "root.json", None, tmp_path, parent=None) == []
        told = agents_db.awaited_agents("other", "other.json", None, tmp_path, parent="a2-parent")
        assert len(told) == (0 if awaited else 1)
        for agent_id in told:
            (notice,) = agents_db.pending_reports(connection, [agent_id])
            assert "受け付けた交代が失敗し" in json.loads(notice["body"])["body"]
            assert (agents_db.read(agent_id, tmp_path) or {})["status"] == "failed"
            agents_db.consume(connection, [notice["id"]])
            assert agents_db.awaited_agents("other", "other.json", None, tmp_path, parent="a2-parent") == []


def test_a_refused_replacement_keeps_an_owner_that_took_over_meanwhile(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        message_id = _handed_over(connection, "request")
        successor = {"owner_root": "next", "owner_writer": "next.json", "launcher": "next", "parent_id": None}
        connection.execute("UPDATE agents SET parent_id=NULL")
        assert agents_db.take_over(connection, ["other"], **successor) == ["a2-one"]
        agents_db.answer(connection, message_id, {"error": {"message": "始められない"}})
        assert _placed(connection) == {**successor, "plugin_root": "/plugin", "cwd": "/work"}
        assert agents_db.awaited_agents("next", "next.json", None, tmp_path, parent=None) == ["a2-one"]


@pytest.mark.parametrize("named", [False, True])
def test_a_refused_replacement_stays_with_a_requester_that_took_over_its_predecessor(
    tmp_path: pathlib.Path, named: bool
) -> None:
    requester = {name: _OTHER[name] for name in ("owner_root", "owner_writer", "launcher", "parent_id")}
    with agents_db.connect(tmp_path) as connection:
        message_id = _handed_over(connection, "request")
        agents_db.take_over(connection, ["launcher"], "a2-one" if named else None, **requester)
        agents_db.answer(connection, message_id, {"error": {"message": "始められない"}})
        assert _placed(connection) == {**requester, "plugin_root": "/plugin", "cwd": "/work"}
        assert agents_db.awaited_agents("other", "other.json", None, tmp_path, parent="a2-parent") == ["a2-one"]


def test_a_refused_replacement_keeps_the_version_a_later_message_needs(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        message_id = _handed_over(connection, "request")
        agents_db.post(connection, "a2-one", "send", {"prompt": "続けて"}, plugin_root=_OTHER["plugin_root"])
        agents_db.answer(connection, message_id, {"error": {"message": "始められない"}})
        assert _placed(connection)["plugin_root"] == _OTHER["plugin_root"]


def test_a_replacement_requested_by_an_older_version_is_still_refused(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        message_id = _handed_over(connection, "request")
        connection.execute("UPDATE messages SET body=json_remove(body, '$.place') WHERE id=?", (message_id,))
        agents_db.answer(connection, message_id, {"error": {"message": "始められない"}})
        assert _placed(connection) == {**_OTHER, "cwd": "/work"}
        assert len(agents_db.pending_reports(connection, ["a2-one"])) == 1


def test_failed_transaction_leaves_no_change(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        with pytest.raises(sqlite3.IntegrityError):
            _create(connection)
        assert len(agents_db.open_requests(connection, "a2-one")) == 1


def test_second_writer_is_refused_before_it_reads(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agents_db_storage, "WRITE_WAIT_SECONDS", 0.0)
    with (
        agents_db.connect(tmp_path) as first,
        agents_db.connect(tmp_path) as second,
        agents_db.transaction(first),
        pytest.raises(sqlite3.OperationalError, match="locked"),
        agents_db.transaction(second),
    ):
        pass


def test_hold_during_probe(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with agents_db.hold("agent-x", tmp_path):
        pass
    probing = threading.Event()
    contended = threading.Event()
    acquire = file_lock.acquire_lock

    def overlap(handle: IO, *, blocking: bool = True) -> None:
        try:
            acquire(handle, blocking=False)
        except OSError:
            contended.set()
            if not blocking:
                raise
            acquire(handle)
        if not blocking and not probing.is_set():
            probing.set()
            contended.wait()

    monkeypatch.setattr(file_lock, "acquire_lock", overlap)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        probe = pool.submit(agents_db.held, "agent-x", tmp_path)
        probing.wait()
        with agents_db.hold("agent-x", tmp_path) as handle:
            assert handle is not None
            assert not probe.result()
            with agents_db.hold("agent-x", tmp_path) as second:
                assert second is None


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


def test_checking_a_lock_never_refuses_the_one_who_takes_it(tmp_path: pathlib.Path) -> None:
    with agents_db.hold("agent-x", tmp_path):
        pass
    stop = threading.Event()

    def check() -> None:
        while not stop.is_set():
            agents_db.held("agent-x", tmp_path)

    checking = threading.Thread(target=check)
    checking.start()
    try:
        for _ in range(300):
            with agents_db.hold("agent-x", tmp_path) as handle:
                assert handle is not None, "確かめているだけの相手を、持ち主とみなした"
    finally:
        stop.set()
        checking.join()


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


def _unversioned(root: pathlib.Path) -> None:
    path = agents_db.database_path(root)
    path.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(agents_db_storage._SCHEMA)
        connection.execute("DROP TABLE conversations")
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0


def test_unversioned_database_is_upgraded_once_and_keeps_its_agents(tmp_path: pathlib.Path) -> None:
    _unversioned(tmp_path)
    with contextlib.closing(sqlite3.connect(agents_db.database_path(tmp_path), isolation_level=None)) as old:
        old.row_factory = sqlite3.Row
        _create(old, "a2-old")
        ready = threading.Barrier(8)

        def open_together(number: int) -> int:
            ready.wait()
            with agents_db.connect(tmp_path) as connection:
                _create(connection, f"a2-{number}")
                return agents_db_storage._schema_version(connection)

        with concurrent.futures.ThreadPoolExecutor(8) as executor:
            assert set(executor.map(open_together, range(8))) == {agents_db_storage.SCHEMA_VERSION}
        _create(old, "a2-old-later")
    assert len(agents_db.rows(state_root=tmp_path)) == 10


def test_newer_database_stays_usable_and_keeps_its_version(tmp_path: pathlib.Path) -> None:
    newer = agents_db_storage.SCHEMA_VERSION + 1
    with agents_db.connect(tmp_path) as connection:
        connection.execute("ALTER TABLE agents ADD COLUMN added TEXT")
        connection.execute("ALTER TABLE messages ADD COLUMN added INTEGER NOT NULL DEFAULT 0")
        connection.execute("ALTER TABLE settings ADD COLUMN added TEXT")
        connection.execute(f"PRAGMA user_version={newer}")
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        agents_db.set_setting(connection, "key", "value")
        agents_db.finish_turn(connection, "a2-one", turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
        assert agents_db.result_waiting(connection, "a2-one")
        assert agents_db.setting(connection, "key") == "value"
        assert agents_db_storage._schema_version(connection) == newer


def test_every_reader_gets_the_same_phase_and_receipt(tmp_path: pathlib.Path) -> None:
    def seen() -> tuple[session_registry.Phase, bool]:
        phase = session_registry.resolve("a2-one", state_root=tmp_path).phase
        (agent,) = agents_db.launched(tmp_path)
        assert agent.working is (phase in session_registry.ACTIVE_PHASES)
        row = agents_db.read("a2-one", tmp_path)
        assert row is not None and row["status"] in ({"starting", "running"} if agent.working else {"completed"})
        assert agents_db.receivable("root", "root.json", None, tmp_path, parent=None) == {"a2-one": agent.awaited}
        return phase, agent.awaited

    phases = session_registry.Phase
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        assert seen() == (phases.RUNNING, True)
        ended = {"turn_seq": 1, "status": "completed"}
        agents_db.update(connection, "a2-one", state="active", conv_id="first", resume={}, row=ended)
        assert not agents_db.held(agents_db.lock_name("a2-one"), tmp_path)
        assert seen() == (phases.RUNNING, True)
        opening = agents_db.opening_request(connection, "a2-one")
        assert opening is not None
        agents_db.finish_turn(
            connection, "a2-one", turn_seq=1, row=ended, result={"status": "completed"}, answers={opening: {}}
        )
        assert seen() == (phases.ENDED, True)
        agents_db.consume(connection, [row["id"] for row in agents_db.pending_reports(connection, ["a2-one"])])
        assert seen() == (phases.ENDED, False)
        for kind, expected in (("effort", phases.ENDED), ("interrupt", phases.ENDED), ("send", phases.RUNNING)):
            number = agents_db.post(connection, "a2-one", kind, {"prompt": "続き"})
            assert number is not None
            assert seen() == (expected, expected is phases.RUNNING)
            agents_db.answer(connection, number, {"delivery": "reply_started"})
        replacement = agents_replacement.request_replacement(
            connection,
            "a2-one",
            {},
            owner_root="root",
            owner_writer="root.json",
            launcher="launcher",
            parent_id=None,
            caller=None,
            plugin_root="/plugin",
        )
        assert replacement is not None
        assert seen() == (phases.RUNNING, True)
        agents_db.update(connection, "a2-one", state="closed")
        assert seen() == (phases.STOPPED, False)


def test_only_unsynced_updates_skip_the_disk_and_stay_visible(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(storage_locations.TEST_ISOLATION_ENV)
    monkeypatch.setattr(sqlite3, "connect", synced_connect)
    with agents_db.connect(tmp_path) as connection, agents_db.connect(tmp_path) as other:
        _create(connection)
        modes: list[str] = []
        connection.set_trace_callback(lambda sql: modes.append(sql.rpartition("=")[2]) if "synchronous=" in sql else None)
        agents_db.update(connection, "a2-one", synced=False, row={"turn_seq": 1, "label": "途中"})
        assert modes == ["NORMAL", "2"]
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        selected = agents_db.agent(other, "a2-one")
        assert selected is not None
        assert "途中" in selected["row"]
        with pytest.raises(sqlite3.IntegrityError):
            agents_db.update(connection, "a2-one", synced=False, state=None)
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        modes.clear()
        agents_db.update(connection, "a2-one", row={"turn_seq": 1})
        assert modes == []


def test_process_that_waited_behind_the_upgrade_writes_nothing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _unversioned(tmp_path)
    transaction = agents_db_storage.transaction
    statements: list[str] = []

    @contextlib.contextmanager
    def after_another_upgrade(connection: sqlite3.Connection) -> Generator[sqlite3.Connection]:
        monkeypatch.setattr(agents_db_storage, "transaction", transaction)
        with agents_db.connect(tmp_path):
            pass
        connection.set_trace_callback(statements.append)
        with transaction(connection):
            yield connection
        connection.set_trace_callback(None)

    monkeypatch.setattr(agents_db_storage, "transaction", after_another_upgrade)
    with agents_db.connect(tmp_path) as connection:
        assert statements == ["BEGIN IMMEDIATE", "PRAGMA user_version", "COMMIT"]
        assert agents_db_storage._schema_version(connection) == agents_db_storage.SCHEMA_VERSION
        statements.clear()
        connection.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(agents_db_storage, "WRITE_WAIT_SECONDS", 0.0)
        with agents_db.connect(tmp_path) as reader:
            assert agents_db.agent(reader, "a2-none") is None
        connection.execute("ROLLBACK")


@pytest.mark.parametrize("reader", ["resolve", "launched", "receivable"])
def test_delivery_between_two_reads_does_not_hide_a_running_agent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    with agents_db.connect(tmp_path) as connection:
        opening = _create(connection)
        agents_db.update(connection, "a2-one", state="done", resume={}, answers={opening: {}})
        number = agents_db.post(connection, "a2-one", "send", {"prompt": "続き"})
        assert number is not None
        second = "open_requests" if reader == "resolve" else "unread_kinds"
        read = getattr(agents_db_reads, second)
        delivered = False

        def after_delivery(*arguments: Any) -> Any:
            nonlocal delivered
            if not delivered:
                delivered = True
                agents_db.update(connection, "a2-one", state="active", answers={number: {"delivery": "reply_started"}})
            return read(*arguments)

        monkeypatch.setattr(agents_db_reads, second, after_delivery)
        match reader:
            case "resolve":
                active = session_registry.resolve("a2-one", state_root=tmp_path).phase in session_registry.ACTIVE_PHASES
            case "launched":
                (agent,) = agents_db.launched(tmp_path)
                active = agent.working and agent.awaited
            case _:
                active = agents_db.receivable("root", "root.json", None, tmp_path, parent=None)["a2-one"]
        assert delivered and active


def _with_ended(state_root: pathlib.Path, count: int) -> None:
    with agents_db.connect(state_root) as connection:
        for agent_id in ("a2-working", "a2-unread", "a2-settled"):
            start = _create(connection, agent_id)
            connection.execute("UPDATE agents SET parent_id='a2-parent' WHERE id=?", (agent_id,))
            agents_db.answer(connection, start, {})
            if agent_id == "a2-working":
                agents_db.update(connection, agent_id, state="active")
            else:
                agents_db.finish_turn(connection, agent_id, turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"})
        settled = agents_db.pending_reports(connection, ["a2-settled"])
        agents_db.consume(connection, [row["id"] for row in settled])
        body = json.dumps({"turn_seq": 1, "status": "completed", "prompt": "x" * 4000})
        with agents_db.transaction(connection):
            connection.executemany(
                "INSERT INTO agents(id, owner_root, owner_writer, launcher, parent_id, cwd, caller, plugin_root, state, row,"
                " resume, created_at, updated_at) VALUES(?,'root','root.json','launcher','a2-parent','/work','{}','/plugin',"
                "'done',?,?,'2026','2026')",
                ((f"a2-ended-{index}", body, body) for index in range(count)),
            )
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _bytes_read() -> int:
    counts = pathlib.Path("/proc/self/io").read_text(encoding="ascii")
    return int(counts.partition("rchar: ")[2].split()[0])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="読み取り量を`/proc/self/io`で数える")
def test_waiting_reads_no_more_when_ended_agents_pile_up(tmp_path: pathlib.Path) -> None:
    def wait_once(state_root: pathlib.Path) -> None:
        for parent in (None, "a2-parent"):
            waited = agents_db.awaited_agents("root", "root.json", "launcher", state_root, parent=parent)
            assert sorted(waited) == ["a2-unread", "a2-working"]
        assert status_reader.load_root("root", state_root, agents=waited).sessions.keys() == set(waited)

    def runner_once(state_root: pathlib.Path) -> None:
        with agents_db.connect(state_root) as connection:
            unsettled = agents_db.children(connection, "a2-parent", unsettled=True)
            assert sorted(row["id"] for row in unsettled) == ["a2-unread", "a2-working"]
            assert [row["id"] for row in agents_db.runnable(connection, 0.0)] == ["a2-working"]

    def admission_once(state_root: pathlib.Path) -> None:
        assert [row["session_id"] for row in agents_capacity.occupying(state_root)] == ["a2-working"]

    def listing_once(state_root: pathlib.Path) -> None:
        listed = agents_db.rows_by_owner(state_root, unsettled=True)
        assert sorted(row["session_id"] for row in listed["root"]) == ["a2-unread", "a2-working"]

    read: dict[tuple[str, int], int] = {}
    for count in (50, 5000):
        state_root = tmp_path / str(count)
        _with_ended(state_root, count)
        for turn in (wait_once, runner_once, admission_once, listing_once):
            before = _bytes_read()
            turn(state_root)
            read[turn.__name__, count] = _bytes_read() - before
    for name in ("wait_once", "runner_once", "admission_once", "listing_once"):
        assert read[name, 5000] < read[name, 50] * 2, read


def test_an_agent_taking_a_follow_up_during_the_count_is_still_occupying(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with agents_db.connect(tmp_path) as connection:
        _create(connection)
        connection.execute("UPDATE agents SET state='done'")
        agents_db.post(connection, "a2-one", "send", {"prompt": "続けて"})
    assert len(agents_capacity.occupying(tmp_path)) == 1
    unsettled = agents_db.unsettled

    def taken_after_reading(connection: sqlite3.Connection) -> list[sqlite3.Row]:
        places = unsettled(connection)
        with agents_db.connect(tmp_path) as runner, agents_db.transaction(runner):
            runner.execute("UPDATE agents SET state='active'")
            runner.execute("UPDATE messages SET consumed_at='2026-12-26T00:00:00+09:00'")
        return places

    monkeypatch.setattr(agents_db, "unsettled", taken_after_reading)
    assert len(agents_capacity.occupying(tmp_path)) == 1


@pytest.mark.parametrize("scope", [agents_db_storage.transaction, agents_db_storage.snapshot])
def test_a_full_disk_is_reported_as_the_original_error(
    tmp_path: pathlib.Path, scope: Callable[[sqlite3.Connection], contextlib.AbstractContextManager[object]]
) -> None:
    with agents_db.connect(tmp_path) as connection:
        pages = connection.execute("PRAGMA page_count").fetchone()[0]
        connection.execute(f"PRAGMA max_page_count={pages}")
        with pytest.raises(sqlite3.OperationalError, match="database or disk is full"), scope(connection):
            connection.execute("INSERT INTO settings VALUES('key', ?)", ("x" * 1_000_000,))
        connection.execute("PRAGMA max_page_count=1000000")
        with agents_db_storage.transaction(connection):
            connection.execute("INSERT INTO settings VALUES('key', 'value')")
