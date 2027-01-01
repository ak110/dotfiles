from __future__ import annotations

import dataclasses
import json
import pathlib
import sqlite3
import subprocess
import sys
import time
from typing import Any, cast

import psutil
import pytest

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import runner, supervisor_handoff, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import (
    agents_db,
    display_time,
    process_tree,
    session_registry,
    storage_locations,
)
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import legacy_registry, process_loop_snapshot_support, subprocess_diagnostics


def test_deliver_hands_the_message_to_the_agents_layer(tmp_path: pathlib.Path) -> None:
    calls: list[tuple[str, str, str, str | None]] = []

    def deliver(root: str, session: str, ident: str, text: str | None) -> str:
        calls.append((root, session, ident, text))
        if text is None:
            raise sqlite3.OperationalError("database is locked")
        return "reserved"

    ops = runner.AgentsOperations(tmp_path)
    ops.supervisor_id = "root"
    server = runner.children.AgentsServer(journal=lambda _: [], deliver=deliver, backlog=lambda _r, _w: ())
    with runner.children.bind_agents_server(server):
        assert ops.deliver("a2-orch", "d-1", "起こす") == supervisor_records.Delivery.WAITING
        with pytest.raises(OSError, match="担当のDBを読み書きできない"):
            ops.deliver("a2-orch", "d-1", None)
        assert ops.deliver("managed-session", "d-1", "起こす") == supervisor_records.Delivery.GONE
    assert calls == [("root", "a2-orch", "d-1", "起こす"), ("root", "a2-orch", "d-1", None)]


def test_a_predecessor_that_cannot_change_conversations_is_closed_before_the_successor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = session_registry.ResumeInfo("codex", str(tmp_path), None, None, None, "delegate", 2, "completed")
    ended = session_registry.SessionResolution(session_registry.Resolution.TERMINAL, info)
    stopped = dataclasses.replace(ended, state=session_registry.Resolution.RELEASED, released_reason="stopped")
    rows = iter((ended, ended, ended, stopped, stopped))
    monkeypatch.setattr(runner.session_registry, "resolve", lambda _: next(rows))
    calls: list[str] = []

    def kill(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args[1])
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(runner.children, "atk", kill)
    ops = runner.AgentsOperations(tmp_path)
    with pytest.raises(OSError, match="確かめられない"):
        ops._replaceable("orch")  # noqa: SLF001
    assert ops._replaceable("orch") is None  # noqa: SLF001
    assert calls == ["kill", "stop", "kill", "stop"], "破棄を確かめられなければ、次の点検で破棄し直す"
    assert ops._replaceable("orch") is None, "破棄済みなら何もしない"  # noqa: SLF001
    assert len(calls) == 4


def test_an_ended_worker_resumed_before_its_discard_keeps_running(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = session_registry.ResumeInfo("codex", str(tmp_path), None, None, None, "delegate", 2, "running")
    running = session_registry.SessionResolution(session_registry.Resolution.RUNNING, info)
    stopped = dataclasses.replace(running, state=session_registry.Resolution.RELEASED, released_reason="stopped")
    rows = iter((running, stopped))
    monkeypatch.setattr(runner.session_registry, "resolve", lambda _: next(rows))
    results = iter((1, 0))
    calls: list[str] = []

    def atk(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args[1])
        return subprocess.CompletedProcess(args, next(results), "", "")

    monkeypatch.setattr(runner.children, "atk", atk)
    ops = runner.AgentsOperations(tmp_path)
    with pytest.raises(OSError, match="確かめられない"):
        ops.discard_ended("worker")
    ops.discard_ended("worker")
    assert calls == ["stop", "stop"], "配送済みの指示を失わせないため、中断しない"


def _orchestrator_arguments(root: pathlib.Path) -> supervisor_records.OrchestratorArguments:
    return {
        "cwd": str(root),
        "label": "orchestrator",
        "claude_quota_override": "試験",
        "step": "orchestrate",
        "prompt": "動く",
    }


@pytest.mark.usefixtures("agents_server_isolation")
def test_supervisor_reads_the_ended_orchestrator_then_wakes_it(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(tmp_path / "state-fixture"))
    fake = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, fake)
    legacy_registry.publish(
        orchestrator,
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine="claude",
        cwd=str(tmp_path),
        turn_seq=1,
    )
    fake.end("worker")
    ops = runner.AgentsOperations(tmp_path)
    ops.supervisor_id = supervisor.supervisor_id
    monkeypatch.setattr(fake, "info", ops.info)

    def child(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[1] == "show"
        result = subprocess_diagnostics.run_with_timeout_diagnostics(
            runner.children.argv(args), cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=45, check=False
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["status"] == "completed"
        return result

    monkeypatch.setattr(runner.children, "atk", child)
    assert supervisor.step(NOW + 5, "gen-1") == "continue"
    ((session, text),) = fake.sent
    assert session == orchestrator and "worker" in text
    assert not supervisor.state.failure_streaks


def test_a_closed_orchestrator_is_replaced_by_a_successor(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(tmp_path / "state-fixture"))
    fake = FakeOps(tmp_path)
    supervisor, first = _started(tmp_path, fake)
    closed = "a2-closed"
    row = {"turn_seq": 1, "status": "completed", "label": "l", "finalized_at": "t", "prompt": "", "engine": "claude"}
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=closed,
            owner_root=supervisor.supervisor_id,
            owner_writer="root.json",
            launcher=supervisor.supervisor_id,
            parent_id=None,
            cwd=str(tmp_path),
            caller={},
            plugin_root=str(tmp_path),
            launch={},
            row=row,
        )
        agents_db.answer(connection, agents_db.opening_request(connection, closed) or 0, {"session_id": closed})
        agents_db.update(connection, closed, state="closed")
    supervisor.state.orchestrator = closed
    fake.end("worker")
    ops = runner.AgentsOperations(tmp_path)
    ops.supervisor_id = supervisor.supervisor_id
    for name in ("info", "deliver"):
        monkeypatch.setattr(fake, name, getattr(ops, name))

    def child(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess_diagnostics.run_with_timeout_diagnostics(
            runner.children.argv(args), cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=45, check=False
        )

    monkeypatch.setattr(runner.children, "atk", child)
    server = runner.children.AgentsServer(journal=lambda _: [], deliver=lambda *_: "gone", backlog=lambda *_: ())
    with runner.children.bind_agents_server(server):
        for offset in (5, 35):
            supervisor.step(NOW + offset, "gen-1")
    assert supervisor.state.orchestrator not in {first, closed, None}
    assert supervisor.state.pending_handoff is None and not supervisor.state.wake_attempts
    assert any("worker" in str(item) for item in supervisor.state.pending), "届かなかった通知を後任へ残す"


def test_stop_waits_for_the_kill_longer_than_the_service_does(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], float]] = []

    def atk(args: list[str], *, session_id: str | None, timeout: float) -> subprocess.CompletedProcess[str]:
        del session_id
        calls.append((list(args), timeout))
        return subprocess.CompletedProcess(args, 0, "{}", "")

    monkeypatch.setattr(runner.children, "atk", atk)
    runner.AgentsOperations(tmp_path).stop("orchestrator")
    kill = next((args, timeout) for args, timeout in calls if args[1] == "kill")
    waited = json.loads(kill[0][kill[0].index("--arguments") + 1])["timeout"]
    assert waited > 0 and kill[1] > waited


@pytest.mark.parametrize("operation", ["info", "stop", "take-over"])
def test_an_operation_whose_children_cannot_be_reclaimed_is_reported_as_failed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    calls: list[str] = []

    def atk(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args[1])
        raise process_tree.ReclaimError(["1234: 回収未確認"], [], context="atk")

    monkeypatch.setattr(runner.children, "atk", atk)
    operations = runner.AgentsOperations(tmp_path)
    if operation == "info":
        info = operations.info("orchestrator")
        assert info.status == runner.sv.UNREACHABLE and "回収未確認" in info.error
    elif operation == "stop":
        operations.stop("orchestrator")
        assert calls == ["kill", "stop"]
    else:
        operations._take_over_children("orchestrator")
        assert len(calls) > 1 and set(calls) == {"transfer-ownership"}
    assert "回収未確認" in capsys.readouterr().out


def test_supervisor_projects_usage_limit_wait_from_show(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    resets_at = "2026-12-07T03:00:00+00:00"
    waiting = {"type": "usage_limit", "limit_type": "five_hour", "resets_at": resets_at}
    replies = iter(
        [
            {"status": "running", "api_error": waiting},
            {"status": "running", "api_error": {**waiting, "elapsed_seconds": 30}},
            {"status": "running", "api_error": {"type": "overload"}},
            {"status": "running", "api_error": {"type": "usage_limit", "limit_type": "seven_day"}},
        ]
    )

    def show(args: list[str], *, session_id: str, timeout: float) -> subprocess.CompletedProcess[str]:
        assert args == ["agents", "show", "orchestrator"]
        assert session_id == "supervisor"
        return subprocess.CompletedProcess(args, 0, json.dumps(next(replies)), "")

    monkeypatch.setattr(runner.children, "atk", show)
    operations = runner.AgentsOperations(tmp_path)
    operations.supervisor_id = "supervisor"
    assert operations.info("orchestrator").status == "running"
    announcement = capsys.readouterr().out
    assert waiting["limit_type"] in announcement and display_time.format_display_iso(resets_at) in announcement
    path = tmp_path / "usage-limit-wait.json"
    recorded = json.loads(path.read_text(encoding="utf-8"))
    assert (recorded["session_id"], recorded["limit_type"], recorded["resets_at"]) == ("orchestrator", "five_hour", resets_at)
    operations.info("orchestrator")
    operations.info("orchestrator")
    assert not capsys.readouterr().out
    assert json.loads(path.read_text(encoding="utf-8")) == recorded
    operations.info("orchestrator")
    assert "不明" in capsys.readouterr().out
    assert json.loads(path.read_text(encoding="utf-8"))["resets_at"] is None


@pytest.mark.parametrize(
    ("status", "record", "expected"),
    [
        ("failed", {"engine": "claude", "claude_connection": "payg"}, "payg"),
        ("failed", {"engine": "claude", "claude_connection": "subscription"}, "subscription"),
        ("failed", {"engine": "codex", "codex_model_provider": "metered"}, "payg"),
        ("running", {"engine": "claude", "claude_connection": "payg"}, None),
        ("failed", None, None),
    ],
)
def test_info_reads_the_connection_of_an_ended_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, status: str, record: dict[str, str] | None, expected: str | None
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_PROVIDER", "metered")
    info = None
    if record is not None:
        engine = record["engine"]
        fields = {name: value for name, value in record.items() if name != "engine"}
        info = session_registry.ResumeInfo(
            engine, str(tmp_path), None, None, None, "delegate", 1, "failed", **cast(Any, fields)
        )
    resolution = session_registry.SessionResolution(session_registry.Resolution.TERMINAL, info)
    monkeypatch.setattr(runner.session_registry, "resolve", lambda _: resolution)
    shown = subprocess.CompletedProcess([], 0, json.dumps({"status": status, "engine": "claude"}), "")
    monkeypatch.setattr(runner.children, "atk", lambda *_args, **_kwargs: shown)
    assert runner.AgentsOperations(tmp_path).info("orchestrator").connection == expected


@pytest.mark.parametrize("status_code", [None, 401], ids=["error", "authentication"])
def test_a_failed_orchestrator_hands_over_the_redacted_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, status_code: int | None
) -> None:
    error: dict[str, Any] = {"message": "合成した失敗\npassword=fake-first " + "x" * 540 + " token=" + "fake-second" * 20}
    if status_code is not None:
        error["apiErrorStatus"] = status_code
    shown = subprocess.CompletedProcess([], 0, json.dumps({"status": "failed", "engine": "claude", "error": error}), "")
    monkeypatch.setattr(runner.children, "atk", lambda *_args, **_kwargs: shown)
    info = runner.AgentsOperations(tmp_path / "operations").info("orchestrator")
    assert info.authentication_failed is (status_code is not None)

    ops = FakeOps(tmp_path)
    supervisor, first = _started(tmp_path, ops)
    current: str | None = first
    for index in range(1, supervisor_handoff.FAILURE_LIMIT + 1):
        assert current is not None
        ops.status[current], ops.errors[current] = "failed", info.error
        supervisor.step(NOW + index * 10, "gen-1")
        current = supervisor.state.orchestrator
    prompts = [arguments["prompt"] for arguments in ops.arguments[1:]]
    stopped = (supervisor.directory / "stopped.json").read_text(encoding="utf-8")
    assert len(prompts) == supervisor_handoff.FAILURE_LIMIT - 1
    for text in (*prompts, stopped):
        assert "状態: failed）。エラー: 合成した失敗" in text
        assert "fake-first" not in text and "fake-second" not in text


def test_periodic_command_result_reaches_a_restarted_supervisor(tmp_path: pathlib.Path) -> None:
    assert not (storage_locations.home() / "dotfiles").exists(), "更新の対象がなく、すぐに終わる仕事を使う"
    operations = runner.AgentsOperations(tmp_path)
    operations.supervisor_id = "sup"
    operations.start_command("run-1", "dotfiles-update", NOW)
    assert operations._commands["run-1"].wait(timeout=60) == 0  # noqa: SLF001
    finished = supervisor_records.CommandResult(False)
    assert operations.command_result("run-1") == finished
    assert runner.AgentsOperations(tmp_path).command_result("run-1") == finished


def test_finished_periodic_commands_are_reaped_even_when_their_result_came_first(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "release"
    script = (
        "import pathlib, sys, time; release, result = map(pathlib.Path, sys.argv[1:]); "
        "part = result.with_suffix('.part'); part.write_text('{\"handoff\": false}'); part.replace(result)\n"
        "while not release.exists(): time.sleep(0.01)"
    )
    monkeypatch.setattr(
        runner.module_launch,
        "command",
        lambda _root, _target, *arguments: [sys.executable, "-c", script, str(release), arguments[-1]],
    )
    operations = runner.AgentsOperations(tmp_path)
    try:
        for ident in ("run-1", "run-2"):
            operations.start_command(ident, "queue", NOW)
        children = [psutil.Process(process.pid) for process in operations._commands.values()]  # noqa: SLF001
        deadline = time.monotonic() + 30
        for ident in ("run-1", "run-2"):
            while (result := operations.command_result(ident)) is supervisor_records.CommandState.RUNNING:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert result == supervisor_records.CommandResult(False)
        operations.reap()
        assert all(child.is_running() for child in children), "結果を渡した後も動いている子を試験する"
    finally:
        release.touch()
    while operations._commands:  # noqa: SLF001
        assert time.monotonic() < deadline
        operations.reap()
        time.sleep(0.01)
    assert not any(child.is_running() for child in children)


def test_periodic_command_left_by_the_previous_supervisor_is_watched_and_stopped(tmp_path: pathlib.Path) -> None:
    operations = runner.AgentsOperations(tmp_path)
    assert operations.command_result("run-1") is supervisor_records.CommandState.LOST
    (tmp_path / "commands").mkdir()
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
        identity = ProcessIdentity.of(child.pid)
        assert identity is not None
        (tmp_path / "commands" / "run-1.process").write_text(json.dumps(identity.payload()), encoding="utf-8")
        assert operations.command_result("run-1") is supervisor_records.CommandState.RUNNING
        operations.stop_command("run-1")
        assert child.wait(timeout=60) != 0
    assert operations.command_result("run-1") is supervisor_records.CommandState.LOST


@pytest.mark.cpu_limit(12.0, reason="定時のキュー点検を、CLIを呼ぶ孫まで実プロセスで通す。")
@pytest.mark.timeout(90)
def test_the_queue_check_completes_in_its_own_process(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(time.time())
    (repo,) = process_loop_snapshot_support.configure_repository(tmp_path, monkeypatch)
    notes = tmp_path / "private-notes"
    process_loop_snapshot_support.write_wi(
        notes / "2026" / "12" / "20261207-100000-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox",
        body="# 古い仕事",
    )
    process_loop_snapshot_support.git(notes, "init", "-b", "main")
    process_loop_snapshot_support.git(notes, "add", ".")
    stamp = f"@{now - 4 * 3600}"
    process_loop_snapshot_support.git(
        notes, "commit", "-m", "古い仕事", env={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    record = lane_records.lanes_root() / "fixture" / "lane-01.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    lane_records.save(record, {"lane": "lane-01", "repo": str(repo), "common_dir": str(repo / ".git"), "wis": []})
    (tmp_path / "supervisor").mkdir()
    (tmp_path / "supervisor" / "state.json").write_text('{"supervisor_id": "sup"}', encoding="utf-8")
    operations = runner.AgentsOperations(tmp_path / "supervisor")
    operations.supervisor_id = "sup"
    operations.start_command("run-1", "queue", now - 1800)
    code = operations._commands["run-1"].wait(timeout=80)  # noqa: SLF001
    log = (tmp_path / "supervisor" / "commands" / "run-1.log").read_text(encoding="utf-8")
    result = operations.command_result("run-1")
    assert code == 0, log
    assert isinstance(result, supervisor_records.CommandResult) and result.neglect is not None, (result, log)
    assert "20261207-100000-001.md" in result.neglect["names"], "起動の判定を読んで、担当がいないWIの時間を数える"


@pytest.mark.parametrize("predecessor", ["orch", "a2-orch"])
def test_a_successor_accepted_by_an_earlier_version_is_adopted_after_the_predecessor_is_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, predecessor: str
) -> None:
    inert: set[str] = set()
    calls: list[str] = []
    ops = runner.AgentsOperations(tmp_path)
    monkeypatch.setattr(ops, "_inert", inert.__contains__)
    monkeypatch.setattr(ops, "stop", lambda session: calls.append("stop") if calls else calls.append("busy"))

    def atk(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args[1])
        return subprocess.CompletedProcess(args, 0 if calls.count(args[1]) > 1 else 1, "", "")

    monkeypatch.setattr(runner.children, "atk", atk)
    known = supervisor_records.Launch("started", "a2-successor")
    monkeypatch.setattr(runner.launches, "ensure", lambda *_args: known)
    arguments = _orchestrator_arguments(tmp_path)
    with pytest.raises(OSError, match="確かめられない"):
        ops.start("orchestrator:1", arguments, predecessor)
    inert.add(predecessor)
    assert ops.start("orchestrator:1", arguments, predecessor).session_id == "a2-successor"
    transfers = [] if predecessor.startswith("a2-") else ["transfer-ownership"] * 2
    assert calls == ["busy", *transfers]
    monkeypatch.setattr(runner.launches, "ensure", lambda *_args: supervisor_records.Launch("started", predecessor))
    ops.start("orchestrator:2", arguments, predecessor)
    assert calls == ["busy", *transfers], "会話を替えた交代では、前任を破棄しない"
