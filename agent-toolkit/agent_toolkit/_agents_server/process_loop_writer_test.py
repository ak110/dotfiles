from __future__ import annotations

import json
import os
import pathlib
import time
import types
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    admission,
    agents_wait,
    delegation_ownership,
    shared_layout,
    wait_journal,
    wait_origins,
    wait_targets,
)
from agent_toolkit._atk.loop import children, runner, sessions, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import agents_db, session_layout, session_registry, state_paths
from agent_toolkit._testing import legacy_registry


def _strand_worker_end(supervisor_id: str) -> None:
    status = shared_layout.status_directory(supervisor_id)
    status.mkdir(parents=True)
    (status / "root.json").write_text(json.dumps({"version": 1, "sessions": []}), encoding="utf-8")
    results = shared_layout.results_directory(supervisor_id)
    results.mkdir()
    (results / "worker-session.json").write_text(
        json.dumps({"status": "completed", "agent_message": "計画を作った", "owner_status_file": f"{supervisor_id}.json"}),
        encoding="utf-8",
    )


def _loop(supervisor: Any, directory: pathlib.Path) -> runner._Loop:
    loop = runner._Loop.__new__(runner._Loop)
    loop.supervisor = supervisor
    loop.waiter = sessions.Waiter(directory / "wait.log")
    loop.host_waiter = sessions.Waiter(directory / "wait-host.log", status_host=supervisor.supervisor_id)
    return loop


@pytest.mark.timeout(60)
def test_a_worker_end_left_for_the_supervisor_writer_wakes_the_orchestrator_by_the_next_check(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ops = FakeOps(tmp_path)
    supervisor, _orchestrator = _started(tmp_path, ops)
    supervisor_id = supervisor.supervisor_id
    _strand_worker_end(supervisor_id)
    journal = wait_journal.journal_path(supervisor_id)
    monkeypatch.setattr(ops, "journal", lambda: wait_journal.entries(journal))
    monkeypatch.setattr(
        children,
        "_server",
        children.AgentsServer(
            journal=lambda _root: [],
            deliver=lambda *_: "gone",
            backlog=wait_origins.writer_backlog,
        ),
    )
    monkeypatch.setattr(children, "_service_scope", None)
    loop = _loop(supervisor, tmp_path / "supervisor")
    capsys.readouterr()

    deadline = time.monotonic() + 50
    loop.waiter.poll(supervisor_id, True)
    while loop.waiter.busy() and time.monotonic() < deadline:
        time.sleep(0.2)
    loop._poll_waiters()
    while (loop.waiter.busy() or loop.host_waiter.busy()) and time.monotonic() < deadline:
        time.sleep(0.2)
    loop._poll_waiters()

    out = capsys.readouterr().out
    absent = [line for line in out.splitlines() if "0件と判定した" in line]
    assert absent, out
    assert f"other_writer_results={supervisor_id}.json:1" in absent[0], "判定値に他の書込主体へ残る結果が出る"
    assert len(absent) == len(set(absent)), "同じ判定値の行は繰り返さない"
    assert [entry["recipient"] for entry in wait_journal.entries(journal)] == [supervisor_id]
    assert wait_origins.writer_backlog(supervisor_id, f"{supervisor_id}.json") == ()

    supervisor.step(NOW + 10, "gen-1")

    ends = [item for item in supervisor.state.pending if item.get("session") == "worker-session"]
    assert [item["status"] for item in ends] == ["completed"]
    path = ends[0]["body"]
    assert path is not None
    body = pathlib.Path(path)
    assert body.parent == tmp_path / "supervisor" / "events" and body.read_text(encoding="utf-8") == "計画を作った"
    loop._poll_waiters()
    assert not loop.host_waiter.busy()
    loop.waiter.close()


@pytest.mark.parametrize("writer", ["root.json", "supervisor-1.json"])
@pytest.mark.parametrize("arrival", ["later", "before_exit"])
def test_wait_only_restarts_for_new_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, writer: str, arrival: str
) -> None:
    root = "supervisor-1"
    supervisor = types.SimpleNamespace(supervisor_id=root, state=types.SimpleNamespace(orchestrator="orchestrator"))
    loop = _loop(supervisor, tmp_path)
    backlog: tuple[str, ...] = ()
    starts: list[str | None] = []
    clock = NOW

    def run(_argv: Any, *, env: dict[str, str], **_options: Any) -> Any:
        nonlocal backlog
        starts.append(env.get(children.STATUS_HOST_ENV))
        if arrival == "before_exit":
            backlog = ("result:worker",)
        return types.SimpleNamespace(poll=lambda: sessions.ABSENT, returncode=sessions.ABSENT)

    monkeypatch.setattr(sessions, "subprocess", types.SimpleNamespace(Popen=run, DEVNULL=None, STDOUT=None))
    monkeypatch.setattr(sessions, "time", types.SimpleNamespace(time=lambda: clock))
    server = children.AgentsServer(
        journal=lambda _root: [], deliver=lambda *_: "gone", backlog=lambda _root, name: backlog if writer == name else ()
    )
    with children.bind_agents_server(server):
        for _ in range(3):
            loop._poll_waiters()
            clock += 60
        assert not starts
        backlog = ("registered:stale",)
        loop._poll_waiters()
        if arrival == "later":
            for _ in range(3):
                clock += 60
                loop._poll_waiters()
            assert len(starts) == 1
            backlog = ("result:worker",)
        assert loop._poll_waiters() is (arrival == "before_exit")
        assert len(starts) == 2
        backlog = ()
        assert loop._poll_waiters()
        clock += 60
        loop._poll_waiters()
        assert starts == [None if writer == "root.json" else root] * 2


def test_transferred_result_published_during_the_wait_scan(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, _ = _started(tmp_path, FakeOps(tmp_path))
    root = supervisor.supervisor_id
    loop = _loop(supervisor, tmp_path)
    owner = session_registry.ProcessIdentity.of(os.getpid())
    assert owner is not None
    legacy_registry.publish(
        "worker", state=legacy_registry.PublicationState.PENDING_RUNNING, processes=(owner,), owner_root_session_id=root
    )
    delegation_ownership.move("worker", previous="former", successor=root, source=(root, "former.json"))
    codes: list[int] = []
    queued = wait_origins.queued_session_ids

    def publish_after_scan(source: str, state_root: pathlib.Path | None) -> set[str] | None:
        ids = queued(source, state_root)
        if source == root and not ids:
            results = shared_layout.results_directory(source)
            results.mkdir(parents=True, exist_ok=True)
            (results / "worker.json").write_text(
                json.dumps({"status": "completed", "owner_status_file": "former.json"}), encoding="utf-8"
            )
            legacy_registry.publish(
                "worker", state=legacy_registry.PublicationState.RESULT_COMPLETED, owner_root_session_id=source
            )
        return ids

    def run(_argv: Any, *, env: dict[str, str], **_options: Any) -> Any:
        with monkeypatch.context() as patch:
            if not codes:
                patch.setattr(wait_origins, "queued_session_ids", publish_after_scan)
            codes.append(agents_wait.wait_for_result(environment=env, deadline=time.monotonic() + 1))
        return types.SimpleNamespace(poll=lambda: codes[-1], returncode=codes[-1])

    monkeypatch.setattr(sessions, "subprocess", types.SimpleNamespace(Popen=run, DEVNULL=None, STDOUT=None))
    server = children.AgentsServer(journal=lambda _: [], deliver=lambda *_: "gone", backlog=wait_origins.writer_backlog)
    with children.bind_agents_server(server):
        for _ in range(3):
            loop._poll_waiters()
    assert codes[-1] == 0
    (entry,) = wait_journal.entries(wait_journal.journal_path(root))
    assert entry["row"]["session_id"] == "worker"


@pytest.mark.parametrize("inherited", [True, False])
@pytest.mark.parametrize("finish_before_poll", [True, False])
def test_runner_notice_and_result_wake_an_idle_supervisor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, inherited: bool, finish_before_poll: bool
) -> None:
    if inherited:
        monkeypatch.setenv(agents_db.AGENT_ENV, "a2-caller")
    else:
        monkeypatch.delenv(agents_db.AGENT_ENV, raising=False)
    supervisor, _ = _started(tmp_path, FakeOps(tmp_path))
    root = supervisor.supervisor_id
    loop = _loop(supervisor, tmp_path)
    codes: list[int] = []

    def finish() -> None:
        agents_db.post(connection, agent, "notice", {"body": "途中", "sent_at": agents_db.now()})
        agents_db.finish_turn(
            connection,
            agent,
            turn_seq=1,
            row={"turn_seq": 1},
            result={
                "status": "completed",
                "turn_seq": 1,
                "finalized_at": agents_db.now(),
                "agent_message": "完了",
            },
        )

    def run(_argv: Any, *, env: dict[str, str], **_options: Any) -> Any:
        if not finish_before_poll:
            finish()
        codes.append(agents_wait.wait_for_result(environment=env, deadline=time.monotonic() + 1))
        return types.SimpleNamespace(poll=lambda: codes[-1], returncode=codes[-1])

    monkeypatch.setattr(sessions, "subprocess", types.SimpleNamespace(Popen=run, DEVNULL=None, STDOUT=None))
    server = children.AgentsServer(journal=lambda _: [], deliver=lambda *_: "gone", backlog=wait_origins.writer_backlog)
    with children.bind_agents_server(server), agents_db.connect() as connection:
        loop._poll_waiters()
        assert not codes
        agent = "a2-worker"
        start = agents_db.create(
            connection,
            agent_id=agent,
            owner_root=root,
            owner_writer="root.json",
            launcher=root,
            parent_id=None,
            cwd=str(tmp_path),
            caller={"environment": {}},
            plugin_root=str(children.PLUGIN_ROOT),
            launch={"mode": "explore"},
            row={"turn_seq": 1},
        )
        agents_db.answer(connection, start, {})
        if finish_before_poll:
            finish()
        loop._poll_waiters()
        assert loop._poll_waiters()
        assert codes == [0]
        assert not agents_db.pending_reports(connection, [agent])
        (entry,) = wait_journal.entries(wait_journal.journal_path(root))
        assert entry["row"]["session_id"] == agent
        assert entry["row"]["status"] == "completed"
        assert pathlib.Path(entry["row"]["notice_path"]).read_text(encoding="utf-8") == "途中"


@pytest.mark.parametrize(
    ("projection", "host_result"), [("root.json", False), ("host", False), ("root.json", True), ("other.json", False)]
)
@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_result_after_projection_switch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, projection: str, host_result: bool, outcome: str
) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    root = supervisor.supervisor_id
    directory = shared_layout.status_directory(root, tmp_path)
    results = shared_layout.results_directory(root, tmp_path)
    results.mkdir(parents=True)
    result = results / "worker.json"
    payload = {
        "status": outcome,
        "turn_seq": 1,
        "finalized_at": "2026-12-12T01:41:19Z",
        "owner_status_file": f"{root}.json" if host_result else "root.json",
    }
    result.write_text(json.dumps(payload), encoding="utf-8")
    writer = f"{root}.json" if projection == "host" else projection
    status = {"version": 1, "sessions": [{"session_id": "worker", "status": outcome, "turn_seq": 1}]}
    (directory / writer).write_text(
        json.dumps(dict(status, host_session_id=None if writer == "root.json" else writer[:-5])), encoding="utf-8"
    )
    journal = wait_journal.journal_path(root, tmp_path)
    monkeypatch.setattr(ops, "journal", lambda: wait_journal.entries(journal))

    def poll(host: bool) -> int:
        env = {"CLAUDE_CODE_SESSION_ID": root}
        if host:
            env["AGENT_TOOLKIT_STATUS_HOST_SESSION"] = root
        return agents_wait.wait_for_result(environment=env, state_root=tmp_path, deadline=time.monotonic())

    assert poll(not host_result) != 0
    assert result.exists()
    code = poll(host_result)
    if projection == "other.json":
        assert code == 3 and result.exists() and not journal.exists()
        return
    assert code == 0 and not result.exists()
    supervisor.step(NOW + 5, "gen-1")
    assert [item["session"] for item in supervisor.state.pending] == ["worker"]
    result.write_text(json.dumps(payload), encoding="utf-8")
    assert poll(False) != 0 and poll(True) != 0
    assert len(wait_journal.entries(journal)) == 1
    ops.status[orchestrator] = "completed"
    deadline = NOW + 5 + supervisor_records.DELIVERY_DEADLINE_SECONDS
    if outcome == "failed":
        assert supervisor.state.pending[0]["status"] == "failed"
        ops.replies = ["not_delivered"]
    supervisor.step(deadline, "gen-1")
    if outcome == "failed":
        assert not ops.sent and not supervisor.state.wake_attempts
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(deadline + 5, "gen-1")
    assert len(ops.sent) == 1 and "worker" in ops.sent[0][1]


def test_stale_registrations_do_not_multiply_root_scans(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = "supervisor"
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    writer = f"{root}.json"
    wait_targets.retain_wait_targets(root, writer, [f"stale-{i}" for i in range(8)], tmp_path)
    directory = shared_layout.status_directory(root, tmp_path)
    status = {"version": 1, "host_session_id": root, "sessions": [{"session_id": "lane"}]}
    (directory / writer).write_text(json.dumps(status), encoding="utf-8")
    original = session_layout.list_root_session_ids
    scans = 0

    def scan(state_root: pathlib.Path | None = None) -> list[str]:
        nonlocal scans
        scans += 1
        if scans == 1:
            notices = shared_layout.notices_directory(root, tmp_path)
            notices.mkdir()
            notice = {"version": 1, "session_id": "lane", "body": "報告", "sent_at": "2026-12-12T01:36:40Z"}
            (notices / "lane.20261212T013640000000.0123456789abcdef.json").write_text(json.dumps(notice), encoding="utf-8")
            results = shared_layout.results_directory(root, tmp_path)
            results.mkdir()
            payload = {
                "status": "completed",
                "owner_status_file": writer,
                "turn_seq": 2,
                "finalized_at": "2026-12-12T01:38:42Z",
            }
            (results / "ci.json").write_text(json.dumps(payload), encoding="utf-8")
        return original(state_root)

    monkeypatch.setattr(session_layout, "list_root_session_ids", scan)
    monkeypatch.setattr(shared_layout, "list_root_session_ids", scan)
    env = {"CLAUDE_CODE_SESSION_ID": root, "AGENT_TOOLKIT_STATUS_HOST_SESSION": root}
    assert agents_wait.wait_for_result(environment=env, state_root=tmp_path, deadline=time.monotonic()) == 0
    entries = wait_journal.entries(wait_journal.journal_path(root, tmp_path))
    assert {entry["row"]["session_id"] for entry in entries} == {"lane", "ci"}
    assert scans <= 2
    log = (tmp_path / "agents-server.log").read_text(encoding="utf-8")
    for event in ("wait_start targets=lane", "wait_target_added session_id=ci", "wait_return reason=collected"):
        (line,) = (line for line in log.splitlines() if event in line)
        assert f"root={root} writer={writer} recipient={root}" in line
    assert "notice:lane:20261212T013640000000.0123456789abcdef" in log and "end:ci:2:" in log
    assert "registered_only=8" in log
    assert "報告" not in log


def test_the_wait_of_the_supervisor_leaves_the_vacancy_for_the_orchestrator(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    root = supervisor.supervisor_id
    monkeypatch.setattr(ops, "vacancy", lambda: admission.vacancy(root))
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(0, "試験"))
    asker = admission.Asker(root, root, "root.json")
    with pytest.raises(admission.Full), admission.seat(asker, model_type="execute", new_work=True):
        pass
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "試験"))
    codes: list[int] = []

    def run(_argv: Any, *, env: dict[str, str], **_options: Any) -> Any:
        codes.append(agents_wait.wait_for_result(environment=env, deadline=time.monotonic() + 1))
        return types.SimpleNamespace(poll=lambda: codes[-1], returncode=codes[-1])

    monkeypatch.setattr(sessions, "subprocess", types.SimpleNamespace(Popen=run, DEVNULL=None, STDOUT=None))
    sessions.Waiter(tmp_path / "wait.log").poll(root, True)
    assert codes and admission.refused(root), "待機が空きの知らせを受け取り済みにした"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1 and "満員で断られていた担当を始められる空きができた" in ops.sent[0][1]
    assert not admission.refused(root)


@pytest.mark.parametrize(
    ("ending", "kept"),
    [("completed", False), ("failed", True), ("handoff", False), ("unconfirmed", True)],
)
def test_refused_starts_reach_the_successor_until_the_told_turn_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ending: str, kept: bool
) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    root = supervisor.supervisor_id
    monkeypatch.setattr(ops, "vacancy", lambda: admission.vacancy(root))
    monkeypatch.setattr(ops, "forget_declined_starts", lambda: admission.forget_declined_starts(root))
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(0, "試験"))
    asker, requested = admission.Asker(root, root, "root.json"), admission.Requested("work", {"prompt": "survey"}, "a2-survey")
    with pytest.raises(admission.Full), admission.seat(asker, model_type="execute", new_work=True, requested=requested):
        pass

    def waiting() -> list[str]:
        return [command.rpartition(" ")[2] for _at, command in admission.refused_starts(root)]

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 5, "gen-1")
    assert not ops.sent and waiting() == ["survey"], "空く前に控えを外した"
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "試験"))
    if ending == "unconfirmed":
        ops.replies = ["unconfirmed"]
    supervisor.step(NOW + 60, "gen-1")
    assert not admission.refused(root) and waiting() == ["survey"], "知らせたターンが終わる前に控えを外した"
    if ending == "handoff":
        request = {"session_id": orchestrator, "note": "", "at": NOW + 61}
        (tmp_path / "supervisor" / "handoff.json").write_text(json.dumps(request), encoding="utf-8")
    ops.status[orchestrator] = "failed" if ending == "failed" else "completed"
    launched: list[list[str]] = []
    start = ops.start
    monkeypatch.setattr(ops, "start", lambda *args, **options: launched.append(waiting()) or start(*args, **options))
    supervisor.step(NOW + 62, "gen-1")
    assert waiting() == (["survey"] if kept else [])
    assert launched == ({"failed": [["survey"]], "handoff": [[]]}.get(ending, []))
