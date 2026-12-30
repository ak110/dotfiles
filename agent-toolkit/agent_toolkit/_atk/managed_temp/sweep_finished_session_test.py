from __future__ import annotations

import datetime
import json
import os
import pathlib
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import finished_sessions, paths, resources, sweep
from agent_toolkit._atk.managed_temp.sweep_test_support import _NOW, _age, _first_sweep_done
from agent_toolkit._atk.managed_temp.sweep_test_support import _default_free_ratio as _default_free_ratio
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import lease as wi_lease
from agent_toolkit._common import (
    agents_db,
    delegated_session,
    message_format,
    process_identity,
    registry_index,
    session_activity,
    session_registry,
    session_review_storage,
    session_state,
    state_paths,
)
from agent_toolkit._testing import legacy_registry, managed_temp_support
from agent_toolkit._testing.git_repository import init_repository, run_git
from agent_toolkit._testing.runner_support import add_child

pytestmark = pytest.mark.windows


@pytest.fixture(name="dead_token")
def _dead_token(monkeypatch: pytest.MonkeyPatch) -> str:
    return managed_temp_support.ended_owner_token(monkeypatch)


@pytest.fixture(autouse=True)
def _quiet_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=90))
    monkeypatch.setattr(resources, "process_references", lambda: [])
    ended = process_identity.ProcessIdentity(999999, 1.0, "dead")
    roots = {"conversation": ended, "ended-parent": ended, "living-parent": process_identity.ProcessIdentity.of(os.getpid())}
    recorded = session_activity.recorded_root_process
    monkeypatch.setattr(
        session_activity, "recorded_root_process", lambda session, **options: roots.get(session) or recorded(session, **options)
    )


def _session(session_id: str, *, owner: str | None) -> pathlib.Path:
    area = managed_temp.resolve_session_temp(session_id)
    if owner is not None:
        (area / sweep.OWNER_FILE).write_text(owner, encoding="ascii")
    (area / "work").mkdir()
    (area / "work" / "copy.bin").write_text("x", encoding="utf-8")
    (area / "bundle.git").write_text("x", encoding="utf-8")
    return area


def _register(session_id: str, *, state: str, launcher: str | None = "conversation") -> None:
    payload: dict[str, object] = {"session_id": session_id, "updated_at": "2026-10-20T00:00:00+00:00"}
    if state == "released":
        payload.update(version=3, released_reason="retention_expired")
    else:
        identity = process_identity.ProcessIdentity.of(os.getpid())
        assert identity is not None
        payload.update(
            version=2,
            terminal=state == "terminal",
            engine="codex",
            cwd=os.getcwd(),
            model=None,
            effort=None,
            model_type=None,
            launch_kind="delegate",
            turn_seq=1,
            status="completed" if state == "terminal" else "running",
            processes=[session_registry.process_payload(identity)],
        )
    if launcher is not None:
        payload[session_registry.LAUNCHER_KEY] = launcher
    directory = session_registry.registry_directory()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{session_id}.json").write_text(json.dumps(payload), encoding="utf-8")
    expected = {
        "terminal": session_registry.Resolution.TERMINAL,
        "released": session_registry.Resolution.RELEASED,
        "running": session_registry.Resolution.RUNNING,
    }[state]
    assert session_registry.resolve(session_id).state is expected


def _lease(session_id: str, *, legacy: bool = False) -> None:
    notes = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    entry = notes / "2026" / "10" / "20261025-000000-001.md"
    entry.parent.mkdir(parents=True, exist_ok=True)
    acquired = _NOW - datetime.timedelta(hours=1)
    if legacy:
        held = wi_lease.Lease("lease-id", "host", session_id, True, True, acquired, acquired + datetime.timedelta(hours=6))
        metadata = {"type": "awi", "state": "processing", wi_lease.LEGACY_KEY: held.to_frontmatter()}
    else:
        owner = wi_lease.Owner("owner-id", "host", wi_lease.Kind.DELEGATE, session_id, None, acquired)
        metadata = {"type": "awi", "state": "processing", wi_lease.KEY: owner.to_frontmatter()}
    entry.write_text(wi_frontmatter.serialize_frontmatter(metadata, "# 処理中\n"), encoding="utf-8")
    assert finished_sessions.processing_sessions(notes) == {session_id}


def _sweep() -> list[pathlib.Path]:
    result = managed_temp.sweep_managed_temp(now=_NOW, force=True)
    assert not result.failed
    return result.deleted


@pytest.mark.parametrize("case", ["owner-exited", "terminal", "released", "terminal-live-owner", "ended-ancestor"])
def test_finished_session_is_reclaimed_after_one_day(case: str, dead_token: str) -> None:
    owner = {"owner-exited": dead_token, "terminal-live-owner": sweep.owner_token()}.get(case)
    area = _session("finished", owner=owner)
    if case in {"terminal", "terminal-live-owner", "ended-ancestor"}:
        _register("finished", state="terminal", launcher="parent" if case == "ended-ancestor" else "conversation")
    elif case == "released":
        _register("finished", state="released")
    if case == "ended-ancestor":
        _register("parent", state="released")
    _age(area, 2)

    assert area in _sweep()
    assert not area.exists()


@pytest.mark.parametrize(
    "case",
    [
        "live-owner",
        "recent",
        "pending",
        "live-ancestor",
        "unconfirmed-ancestor",
        "leased",
        "legacy-leased",
        "registry-running",
        "undetermined",
    ],
)
def test_session_outside_early_reclaim_is_kept(case: str, dead_token: str, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = {"live-owner": sweep.owner_token(), "undetermined": None}.get(case, dead_token)
    area = _session("kept", owner=owner)
    if case == "pending":
        monkeypatch.setattr(registry_index, "pending_conversations", lambda *_: {"kept"})
    elif case == "live-ancestor":
        _register("kept", state="terminal", launcher="parent")
        _register("parent", state="released", launcher="living-parent")
    elif case == "unconfirmed-ancestor":
        _register("kept", state="terminal", launcher="unrecorded")
    elif case in {"leased", "legacy-leased"}:
        _lease("kept", legacy=case == "legacy-leased")
    elif case == "registry-running":
        _register("kept", state="running")
    _age(area, 0.5 if case == "recent" else 2)

    assert area not in _sweep()
    assert (area / "work" / "copy.bin").is_file()


def _agent(name: str, parent: str | None, *, status: str = "completed", launcher: str = "conversation") -> None:
    add_child(f"a2-{name}", parent and f"a2-{parent}", status=status, label=name, launcher=launcher)
    with agents_db.connect() as connection:
        connection.execute("UPDATE agents SET conv_id=? WHERE id=?", (name, f"a2-{name}"))


def _receive(name: str) -> None:
    with agents_db.connect() as connection:
        reports = agents_db.pending_reports(connection, [f"a2-{name}"])
        agents_db.consume(connection, [report["id"] for report in reports])


@pytest.mark.parametrize(
    ("case", "kept"),
    [
        ("parent-ended", False),
        ("parent-running", True),
        ("parent-handing-over", True),
        ("closed", False),
        ("conversation-ended", False),
        ("conversation-open", True),
        ("supervisor-stopped", True),
        ("legacy-interrupted", False),
    ],
)
def test_an_unreceived_result_keeps_the_area_only_while_someone_can_receive_it(case: str, kept: bool, dead_token: str) -> None:
    area = _session("child", owner=dead_token)
    (area / paths.AUTOMATED_SESSION_MARKER).write_text("", encoding="utf-8")
    if case in {"supervisor-stopped", "parent-handing-over"}:
        directory = state_paths.state_dir() / "process-loop" / "supervisor"
        directory.mkdir(parents=True)
        (directory / "state.json").write_text(json.dumps({"supervisor_id": "supervisor"}), encoding="utf-8")
    if case.startswith("parent-"):
        launcher = "supervisor" if case == "parent-handing-over" else "conversation"
        _agent("parent", None, status="running" if case == "parent-running" else "completed", launcher=launcher)
        if case == "parent-ended":
            _receive("parent")
        _agent("child", "parent", launcher="parent")
    elif case == "legacy-interrupted":
        legacy_registry.publish(
            "child",
            state=legacy_registry.PublicationState.RESULT_INTERRUPTED,
            interruption=session_registry.OWNER_SERVER_STOPPED,
            launcher_session_id="conversation",
        )
    else:
        launchers = {"conversation-open": "living-parent", "supervisor-stopped": "supervisor"}
        _agent("child", None, launcher=launchers.get(case, "conversation"))
    if case == "closed":
        with agents_db.connect() as connection:
            connection.execute("UPDATE agents SET state='closed' WHERE id='a2-child'")
    # 待ちによる保護は期限を過ぎても続くため、7日の期限を過ぎた領域で確かめる。 pyfltr: allow-comment(判断の理由)
    _age(area, 8)

    assert (area not in _sweep()) is kept


def test_a_launcher_resumed_during_the_sweep_keeps_the_area(dead_token: str) -> None:
    area = _session("child", owner=dead_token)
    _register("child", state="terminal", launcher="parent")
    _register("parent", state="terminal", launcher="ended-parent")
    found = finished_sessions.FinishedSessions(dict)
    assert found.reclaimable(area)[0]
    _register("parent", state="running", launcher="ended-parent")
    assert not found.reclaimable(area)[0]


def test_undetermined_session_is_reclaimed_after_seven_days() -> None:
    area = _session("undetermined", owner=None)
    _age(area, 8)

    assert area in _sweep()


def test_finished_session_keeps_registered_worktree_and_reclaims_siblings(tmp_path: pathlib.Path, dead_token: str) -> None:
    repo = init_repository(tmp_path / "repo", initial_branch="main", commit_message="base")
    area = _session("finished-worktree", owner=dead_token)
    worktree = area / "trial"
    run_git(repo, "worktree", "add", "--detach", str(worktree))
    (worktree / "dirty").write_text("keep", encoding="utf-8")
    _age(area, 2)

    deleted = _sweep()

    assert area / "work" in deleted and area / "bundle.git" in deleted
    assert (worktree / "dirty").is_file()


def _register_contract(session_id: str, state: str, contract: pathlib.Path) -> None:
    notice = message_format.auto_message(
        f"{delegated_session.OWN_REQUEST_LINE_PREFIX}{contract / 'startup-request.md'}\n本文",
        source="agents-server",
        kind=delegated_session.OWN_CONTRACT_KIND,
    )
    _register(session_id, state=state)
    path = session_registry.registry_directory() / f"{session_id}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**record, "prompt": f"依頼\n\n{notice}"}), encoding="utf-8")


@pytest.mark.parametrize("pressure", [False, True], ids=["daily", "pressure"])
def test_automated_sessions_and_auxiliary_areas_reclaim_after_one_hour(
    dead_token: str, monkeypatch: pytest.MonkeyPatch, pressure: bool
) -> None:
    if pressure:
        _first_sweep_done()
        monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=1000, free=20))

    manual = _session("manual-two-hours", owner=dead_token)
    marked = _session("auto-marked", owner=dead_token)
    (marked / paths.AUTOMATED_SESSION_MARKER).write_text("", encoding="utf-8")
    delegated_done = _session("auto-registry", owner=sweep.owner_token())
    _register("auto-registry", state="terminal")
    recent_auto = _session("auto-recent", owner=dead_token)
    (recent_auto / paths.AUTOMATED_SESSION_MARKER).write_text("", encoding="utf-8")

    runs_dir = state_paths.state_dir() / "run-skill" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_done = _session("run-skill-done", owner=dead_token)
    (runs_dir / ("a" * 32 + ".json")).write_text(
        json.dumps({"session_id": "run-skill-done", "status": "completed"}), encoding="utf-8"
    )
    run_paused = _session("run-skill-paused", owner=dead_token)
    (runs_dir / ("b" * 32 + ".json")).write_text(
        json.dumps({"session_id": "run-skill-paused", "status": "interrupted"}), encoding="utf-8"
    )

    supervisor_dir = state_paths.state_dir() / "process-loop" / "supervisor"
    supervisor_dir.mkdir(parents=True, exist_ok=True)
    orchestrator = _session("idle-orchestrator", owner=dead_token)
    _register("idle-orchestrator", state="released")
    (supervisor_dir / "state.json").write_text(
        json.dumps({"supervisor_id": "sup-1", "orchestrator": "idle-orchestrator"}), encoding="utf-8"
    )

    contract_done, contract_active, contract_unregistered = (
        managed_temp.create_managed_temp("work-contract") for _ in range(3)
    )
    for contract in (contract_done, contract_active, contract_unregistered):
        (contract / "work-contract.md").write_text("契約", encoding="utf-8")
    _register_contract("finished-worker", "terminal", contract_done)
    _register_contract("running-worker", "running", contract_active)

    batch_done = managed_temp.create_managed_temp("review-batch")
    (batch_done / "conversation.md").write_text("done", encoding="utf-8")
    batch_failed = managed_temp.create_managed_temp("review-batch")
    (batch_failed / "conversation.md").write_text("retry", encoding="utf-8")
    review_runs = session_review_storage.directory() / "runs"
    review_runs.mkdir(parents=True, exist_ok=True)
    (review_runs / ("c" * 32 + ".json")).write_text(
        json.dumps({"status": "completed", "prepared": [{"work_dir": str(batch_done)}]}), encoding="utf-8"
    )
    (review_runs / ("d" * 32 + ".json")).write_text(
        json.dumps({"status": "failed", "prepared": [{"work_dir": str(batch_failed)}]}), encoding="utf-8"
    )

    two_hours = 2 / 24
    for target in (
        manual,
        marked,
        delegated_done,
        run_done,
        run_paused,
        orchestrator,
        contract_done,
        contract_active,
        contract_unregistered,
        batch_done,
        batch_failed,
    ):
        _age(target, two_hours)
    _age(recent_auto, 0.5 / 24)

    result = managed_temp.sweep_managed_temp(now=_NOW, force=not pressure)
    assert not result.failed
    deleted = set(result.deleted)

    assert {marked, delegated_done, run_done, contract_done, batch_done} <= deleted
    for kept in (manual, recent_auto, run_paused, orchestrator, contract_active, contract_unregistered, batch_failed):
        assert kept not in deleted and kept.is_dir()


def _refer(source: str, target: pathlib.Path) -> None:
    text = f"引き継ぎ記録: {target}\n続きはこの記録から始める"
    if source == "lane-report":
        path = state_paths.state_dir() / "lanes" / "repo" / "reports" / "lane-1-blocked.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"blocker": {"detail": text}}, ensure_ascii=False), encoding="utf-8")
    elif source == "released-followup":
        _session("living-parent", owner=sweep.owner_token())
        _register("successor", state="terminal", launcher="living-parent")
        path = session_registry.registry_directory() / "successor.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(
            json.dumps({**record, "prompt": "依頼", "followup_prompts": [text]}, ensure_ascii=False), encoding="utf-8"
        )
        legacy_registry.release("successor", reason="retention_expired")
        assert "followup_prompts" not in json.loads(path.read_text(encoding="utf-8"))
    elif source == "running-request":
        _register("successor", state="running")
        path = session_registry.registry_directory() / "successor.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**record, "prompt": text}, ensure_ascii=False), encoding="utf-8")
    else:
        _lease("successor")
        notes = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
        with (notes / "2026" / "10" / "20261025-000000-001.md").open("a", encoding="utf-8") as entry:
            entry.write(text)


@pytest.mark.parametrize("source", ["lane-report", "running-request", "released-followup", "processing-wi"])
def test_records_referenced_by_the_successor_survive_early_reclaim(dead_token: str, source: str) -> None:
    handoff, evidence, unrelated = (_session(name, owner=dead_token) for name in ("previous", "older", "unrelated"))
    for area in (handoff, evidence, unrelated):
        (area / paths.AUTOMATED_SESSION_MARKER).write_text("", encoding="utf-8")
    record = handoff / "handoff-lane.md"
    record.write_text(f"証拠の置き場（`$D`）: `{evidence}`\n", encoding="utf-8")
    _refer(source, record)
    for area in (handoff, evidence, unrelated):
        _age(area, 2)

    deleted = _sweep()

    assert unrelated in deleted
    assert handoff not in deleted and evidence not in deleted


def test_unreadable_reference_stops_early_reclaim(dead_token: str, monkeypatch: pytest.MonkeyPatch) -> None:
    area = _session("unknown-references", owner=dead_token)
    (area / paths.AUTOMATED_SESSION_MARKER).write_text("", encoding="utf-8")
    _age(area, 2)

    def fail(*_args: object) -> set[pathlib.Path]:
        raise OSError("読めない")

    with monkeypatch.context() as patched:
        patched.setattr(finished_sessions, "_referenced_areas", fail)
        assert area not in _sweep()
    assert area in _sweep()


def test_hook_state_keeps_wi_owner_and_child_of_living_session(dead_token: str) -> None:
    _session("ended-parent", owner=dead_token)
    _session("living-parent", owner=sweep.owner_token())
    _register("owner", state="terminal", launcher="ended-parent")
    _register("child", state="terminal", launcher="living-parent")
    _register("done", state="terminal", launcher="ended-parent")
    _lease("owner")
    for name in ("owner", "child", "done"):
        session_state.update_state(name, session_state.set_automated_session)
        _age(session_state.state_path(name), 2)

    removed = session_state.sweep_stale_states(
        now=_NOW.timestamp(), protected_sessions=finished_sessions.protected_state_sessions
    )

    assert removed == 1
    assert not session_state.state_path("done").exists()


def test_hook_state_automated_flag_marks_session_for_one_hour_reclaim(dead_token: str) -> None:
    area = _session("state-marked", owner=dead_token)
    (session_state.state_path("state-marked").parent.parent / "session-activity").mkdir(parents=True, exist_ok=True)
    identity = process_identity.ProcessIdentity(999999, 1.0, "dead")
    (state_paths.state_dir() / "session-activity" / "state-marked.json").write_text(
        json.dumps({"root_process": identity.payload()}), encoding="utf-8"
    )
    session_state.update_state("state-marked", session_state.set_automated_session)
    _age(area, 2 / 24)

    assert area in _sweep()
