from __future__ import annotations

import json
import pathlib
import time
import types
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import admission, agents_wait, shared_layout, wait_journal, wait_origins, wait_targets
from agent_toolkit._atk.loop import children, runner, sessions, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import session_layout, state_paths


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
    loop.host_waiter = sessions.Waiter(directory / "wait-host.log", status_host=supervisor.supervisor_id, retry_absent=False)
    loop._host_absent_backlog = None
    loop._host_started_backlog = None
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


class _FakeWaiter:
    def __init__(self, code: int, before_exit: Any = None) -> None:
        self.code = code
        self.spawned = 0
        self.finished = False
        self.before_exit = before_exit

    def busy(self) -> bool:
        return False

    def exit_code(self) -> int | None:
        return self.code if self.finished else None

    def poll(self, session_id: str, wanted: bool) -> bool:
        del session_id
        finished, self.finished = self.finished, False
        if wanted:
            self.spawned += 1
            self.finished = True
            if self.before_exit is not None:
                self.before_exit(self.spawned)
        return finished


def _backlog_loop(monkeypatch: pytest.MonkeyPatch, backlog: list[tuple[str, ...]]) -> runner._Loop:
    monkeypatch.setattr(
        children,
        "_server",
        children.AgentsServer(
            journal=lambda _root: [],
            deliver=lambda *_: "gone",
            backlog=lambda _root, _writer: backlog[0],
        ),
    )
    loop = runner._Loop.__new__(runner._Loop)
    loop._host_absent_backlog = None
    loop._host_started_backlog = None
    return loop


def test_unchanged_stale_backlog_does_not_restart_the_writer_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    backlog: list[tuple[str, ...]] = [("registered:stale-session",)]
    loop = _backlog_loop(monkeypatch, backlog)
    waiter = _FakeWaiter(sessions.ABSENT)
    loop.host_waiter = cast(Any, waiter)

    for _ in range(5):
        loop._poll_host_waiter("supervisor-1")
    assert waiter.spawned == 1, "同じ古い登録だけでは繰り返し起動しない"

    backlog[0] = ("registered:stale-session", "result:worker-session")
    loop._poll_host_waiter("supervisor-1")
    loop._poll_host_waiter("supervisor-1")
    assert waiter.spawned == 2, "材料が変われば起動し直す"

    backlog[0] = ()
    loop._poll_host_waiter("supervisor-1")
    assert waiter.spawned == 2, "材料が無ければ起動しない"


def test_a_result_that_appears_after_the_absent_decision_restarts_the_writer_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    backlog: list[tuple[str, ...]] = [("registered:stale-session",)]

    def appear_after_first_decision(spawned: int) -> None:
        if spawned == 1:
            backlog[0] = ("registered:stale-session", "result:worker-session")

    loop = _backlog_loop(monkeypatch, backlog)
    waiter = _FakeWaiter(sessions.ABSENT, before_exit=appear_after_first_decision)
    loop.host_waiter = cast(Any, waiter)

    loop._poll_host_waiter("supervisor-1")
    loop._poll_host_waiter("supervisor-1")
    assert waiter.spawned == 2, "0件の判定の後に現れた結果のために起動し直す"
    for _ in range(3):
        loop._poll_host_waiter("supervisor-1")
    assert waiter.spawned == 2, "その起動も0件なら、同じ材料のままでは繰り返さない"


def test_the_writer_wait_does_not_delay_a_restart_after_an_absent_end(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Exited:
        returncode = sessions.ABSENT

        def poll(self) -> int:
            return sessions.ABSENT

    monkeypatch.setattr(sessions, "time", types.SimpleNamespace(time=lambda: NOW))
    for retry_absent, delayed in ((False, False), (True, True)):
        waiter = sessions.Waiter(tmp_path / f"wait-{retry_absent}.log", retry_absent=retry_absent)
        waiter.process = cast(Any, _Exited())
        waiter.poll("supervisor-1", False)
        assert (waiter.not_before > NOW) is delayed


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
