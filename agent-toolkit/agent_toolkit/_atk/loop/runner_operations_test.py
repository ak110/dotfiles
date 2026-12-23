"""スーパーバイザーが`atk`を通して行う、起動・送信・照会・解放・定期の仕事の操作の振る舞い。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Any, cast

import pytest

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import runner, supervisor_handoff, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import (
    agents_db,
    agents_generation_index,
    display_time,
    runtime_environment,
    service_distribution,
    session_registry,
    storage_locations,
)
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import process_loop_snapshot_support, subprocess_diagnostics


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (1, "unknown session: x\n配送区分: rejected\n次の操作: 新規に起動する", "", "unresumable"),
        (1, "", "error.recovery=no_resume_info: x\n配送区分: rejected\n次の操作: 新規に起動する", "unresumable"),
        (1, "unknown session: x", "", "send_failed"),
        (1, "session is being interrupted: x\n配送区分: resendable", "", "send_failed"),
        (1, "send_message timed out: x; delivery is undetermined\n配送区分: undetermined", "", "send_failed"),
        (1, "", "失敗: 管理サービスが起動していないため、send_messageを実行していません。", "send_failed"),
        (1, "", "失敗: send_messageの成否を確定できません: TimeoutError", "send_failed"),
        (1, "追送は未配送です: 接続先が閉じた", "", "send_failed"),
        (4, "", "失敗: 世代を確かめられない", "send_failed"),
        (1, "send_message timed out: x; message was not delivered (waiting for a slot)", "", "send_failed"),
        (1, "send_message timed out: x; delivery is undetermined", "", "send_failed"),
        (1, "同じsessionの再開が別の処理で進行しています: x", "", "send_failed"),
        (0, '{"delivery": "reply_failed"}', "", "reply_failed"),
    ],
)
def test_send_replaces_only_a_missing_conversation_at_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str, stderr: str, expected: str | None
) -> None:
    """管理サービスが同じ内容では送れない（配送区分rejected）と示した会話だけを即時の交代とする。  pyfltr: allow-comment

    送り直せる・配送不明・区分の無い旧版の応答は一時的な失敗として返し、交代は続いた時間でスーパーバイザーが決める。
    """
    result = subprocess.CompletedProcess([], returncode, stdout, stderr)
    monkeypatch.setattr(runner.children, "ensure_service", lambda _session_id: None)
    monkeypatch.setattr(runner.children, "atk", lambda *_args, **_kwargs: result)
    assert runner.AgentsOperations(tmp_path).send("orchestrator", "起こす") == expected


def test_send_reports_a_failed_child_as_a_failed_send(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def atk(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["atk"], 180)

    monkeypatch.setattr(runner.children, "ensure_service", lambda _session_id: None)
    monkeypatch.setattr(runner.children, "atk", atk)
    operations = runner.AgentsOperations(tmp_path)
    assert operations.send("orchestrator", "起こす") == "send_failed"
    assert operations.send_wake("orchestrator", "起こす", "delivery-1") == supervisor_records.WakeResult.UNCONFIRMED
    operations.stop("orchestrator")


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (0, '{"delivery": "reply_started"}', "", supervisor_records.WakeResult.ACCEPTED),
        (0, '{"delivery": "reply_duplicate"}', "", supervisor_records.WakeResult.ACCEPTED),
        (0, '{"delivery": "reply_handoff_required"}', "", supervisor_records.WakeResult.HANDOFF),
        (1, "", "配送区分: rejected", supervisor_records.WakeResult.HANDOFF),
        (1, "", "unknown session: x", supervisor_records.WakeResult.UNCONFIRMED),
        (1, "追送は未配送です: 接続口を閉じた", "", supervisor_records.WakeResult.RETRY),
        (
            1,
            "",
            "失敗: 管理サービスが起動していないため、send_messageを実行していません。管理領域: test",
            supervisor_records.WakeResult.RETRY,
        ),
        (1, "成否の未確定。追送は未配送です: 接続口を閉じた", "", supervisor_records.WakeResult.UNCONFIRMED),
        (0, '{"delivery": "reply_failed"}', "", supervisor_records.WakeResult.UNCONFIRMED),
        (0, '{"delivery": "reply_ambiguous"}', "", supervisor_records.WakeResult.UNCONFIRMED),
        (0, "{invalid", "", supervisor_records.WakeResult.UNCONFIRMED),
        (1, '{"delivery": "reply_started"}', "", supervisor_records.WakeResult.UNCONFIRMED),
    ],
)
def test_wake_correlates_the_exact_request_and_does_not_interpret_unreliable_responses(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stdout: str,
    stderr: str,
    expected: supervisor_records.WakeResult,
) -> None:
    result = subprocess.CompletedProcess([], returncode, stdout, stderr)

    def send(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[:-1] == ["agents", "send-message", "--arguments-file"]
        request = json.loads(pathlib.Path(args[-1]).read_text(encoding="utf-8"))
        assert request == {"session_id": "orch", "delivery_id": "delivery-1", "prompt": "[end-1] 担当が終了", "timeout": 120}
        return result

    monkeypatch.setattr(runner.children, "ensure_service", lambda _session_id: None)
    monkeypatch.setattr(runner.children, "atk", send)
    ops = runner.AgentsOperations(tmp_path)
    monkeypatch.setattr(ops, "_wake_mark", lambda *_: None)
    assert ops.send_wake("orch", "[end-1] 担当が終了", "delivery-1") == expected


@pytest.mark.parametrize(
    ("mark", "expected"),
    [
        (None, supervisor_records.WakeResult.RETRY),
        ("accepted", supervisor_records.WakeResult.ACCEPTED),
        ("reserved", supervisor_records.WakeResult.UNCONFIRMED),
        ("unconfirmed", supervisor_records.WakeResult.UNCONFIRMED),
        ("not_delivered", supervisor_records.WakeResult.RETRY),
        ("unreachable", supervisor_records.WakeResult.UNCONFIRMED),
    ],
)
def test_resendable_wake_only_retries_when_no_acceptance_or_unsettled_reservation_remains(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mark: str | None,
    expected: supervisor_records.WakeResult,
) -> None:
    def delivery(_root: str, session: str, ident: str) -> dict[str, str] | None:
        assert (session, ident) == ("orch", "d-1")
        if mark == "unreachable":
            raise OSError("管理表を取得できない")
        return {"mark": mark} if mark is not None else None

    result = subprocess.CompletedProcess([], 1, "", "配送区分: resendable")
    monkeypatch.setattr(runner.children, "atk", lambda *_args, **_kwargs: result)
    with runner.children.bind_agents_server(
        runner.children.AgentsServer(
            ensure=lambda _: None, journal=lambda _: [], delivery=delivery, scope=lambda _: "test", backlog=lambda _r, _w: ()
        )
    ):
        ops = runner.AgentsOperations(tmp_path)
        assert ops.send_wake("orch", "起こす", "d-1") == expected
        assert ops.send("orch", "追送") == "send_failed"
        result = subprocess.CompletedProcess([], 0, '{"delivery":"reply_failed"}', "")
        retry = supervisor_records.WakeResult.RETRY
        assert ops.send_wake("orch", "起こす", "d-1") == (
            retry if mark == "not_delivered" else supervisor_records.WakeResult.UNCONFIRMED
        )


def test_release_requires_formal_end_and_successful_stop_or_a_durable_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal = session_registry.SessionResolution(
        session_registry.Resolution.TERMINAL,
        session_registry.ResumeInfo("codex", str(tmp_path), None, None, None, "delegate", 2, "completed"),
    )
    rows = iter(
        (
            session_registry.SessionResolution(session_registry.Resolution.MISSING),
            session_registry.SessionResolution(session_registry.Resolution.UNREADABLE),
            session_registry.SessionResolution(session_registry.Resolution.RUNNING),
            dataclasses.replace(terminal, inferred_terminal=True),
            dataclasses.replace(terminal, resume_pending=True),
            terminal,
            terminal,
            terminal,
            dataclasses.replace(terminal, state=session_registry.Resolution.RELEASED, released_reason="stopped"),
        )
    )
    monkeypatch.setattr(runner.session_registry, "resolve", lambda _: next(rows))
    replies = iter((1, 0))
    calls: list[list[str]] = []
    ensured: list[str] = []

    def ensure(session: str) -> None:
        ensured.append(session)
        if len(ensured) == 1:
            raise RuntimeError("管理サービスを起動できない")

    def stop(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert len(ensured) == len(calls) + 2
        calls.append(args)
        return subprocess.CompletedProcess(args, next(replies), "", "")

    monkeypatch.setattr(runner.children, "atk", stop)
    monkeypatch.setattr(runner.children, "ensure_service", ensure)
    ops = runner.AgentsOperations(tmp_path)
    assert [ops.release_predecessor("orch") for _ in range(9)] == [False] * 7 + [True, True]
    assert len(ensured) == 3
    assert calls == [["agents", "stop", "--arguments", '{"session_id": "orch"}']] * 2


def _orchestrator_arguments(root: pathlib.Path) -> supervisor_records.OrchestratorArguments:
    return {
        "cwd": str(root),
        "whole_contract_path": str(root / "contract.md"),
        "label": "orchestrator",
        "claude_quota_override": "試験",
        "mode": "delegate",
        "model_type": "orchestrate",
        "prompt": "動く",
    }


def test_start_and_send_bring_back_a_service_that_ended_while_idle(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-10、起動を休む間に管理サービスが無操作で終了し、休止明けの照会が接続拒否で落ちた。  pyfltr: allow-comment"""
    alive = False

    def ensure_service(_session_id: str) -> None:
        nonlocal alive
        alive = True

    def atk(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if not alive:
            return subprocess.CompletedProcess(args, 1, "", "ConnectionRefusedError: [Errno 111] Connection refused")
        reply = {"delivery": "reply_started"} if args[1] == "send-message" else {"request_status": "started", "session_id": "s"}
        return subprocess.CompletedProcess(args, 0, json.dumps(reply), "")

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)
    monkeypatch.setattr(runner.children, "atk", atk)
    operations = runner.AgentsOperations(tmp_path)
    assert operations.start("orchestrator:0", _orchestrator_arguments(tmp_path)).session_id == "s"
    alive = False
    audit: supervisor_records.AuditArguments = {
        "cwd": str(tmp_path),
        "whole_contract_path": str(tmp_path / "contract.md"),
        "label": "audit",
        "claude_quota_override": "試験",
        "mode": "task",
        "subagent_md_path": "audit.subagent.md",
        "extra_params": {},
    }
    assert operations.start("audit:0", audit).session_id == "s"
    alive = False
    assert operations.send("s", "起こす") == "reply_started"


@pytest.mark.usefixtures("agents_server_isolation")
def test_supervisor_queries_local_records_then_wakes_without_an_accepting_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受付なしでも公開CLIのshowを通り、同じ点検の送信の入口が既存の起動処理を使う。 pyfltr: allow-comment"""
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(tmp_path / "state-fixture"))
    fake = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, fake)
    session_registry.publish(
        orchestrator,
        state=session_registry.PublicationState.RESULT_COMPLETED,
        engine="claude",
        cwd=str(tmp_path),
        turn_seq=1,
    )
    fake.end("worker")
    ops = runner.AgentsOperations(tmp_path)
    ops.supervisor_id = supervisor.supervisor_id
    monkeypatch.setattr(fake, "info", ops.info)
    monkeypatch.setattr(fake, "send_wake", ops.send_wake)
    directory = service_distribution.normal_namespace(runtime_environment.CallerContext(os.environ, tmp_path))
    calls = []
    started = False

    def ensure(_session_id: str) -> None:
        nonlocal started
        calls.append("ensure")
        assert agents_generation_index.current_generation(directory) is None
        started = True

    def child(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args[1])
        if args[1] == "show":
            assert agents_generation_index.current_generation(directory) is None
            result = subprocess_diagnostics.run_with_timeout_diagnostics(
                runner.children.argv(args), cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=20, check=False
            )
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout)["status"] == "completed"
            return result
        assert args[1] == "send-message" and started
        request = json.loads(pathlib.Path(args[-1]).read_text(encoding="utf-8"))
        assert request["session_id"] == orchestrator and "worker" in request["prompt"]
        return subprocess.CompletedProcess(args, 0, '{"delivery":"reply_started"}', "")

    monkeypatch.setattr(runner.children, "atk", child)
    monkeypatch.setattr(runner.children, "ensure_service", ensure)
    assert supervisor.step(NOW + 5, "gen-1") == "continue"
    assert calls == ["show", "ensure", "send-message"]
    assert not supervisor.state.failure_streaks


def test_a_closed_orchestrator_is_replaced_at_the_first_undelivered_wake(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """破棄された会話への起こしは、公開CLIの応答から未配送と確定し、後任を起動する。  pyfltr: allow-comment"""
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
    for name in ("info", "send_wake", "wake_status", "release_predecessor"):
        monkeypatch.setattr(fake, name, getattr(ops, name))

    def child(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess_diagnostics.run_with_timeout_diagnostics(
            runner.children.argv(args), cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=20, check=False
        )

    monkeypatch.setattr(runner.children, "atk", child)
    monkeypatch.setattr(runner.children, "ensure_service", lambda _session_id: None)
    supervisor.step(NOW + 5, "gen-1")
    assert supervisor.state.orchestrator not in {first, closed, None}
    assert supervisor.state.pending_handoff is None and not supervisor.state.wake_release_required
    assert any("worker" in str(item) for item in supervisor.state.pending), "届かなかった通知を後任へ残す"


def test_a_service_that_cannot_start_is_a_failed_query(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def ensure_service(_session_id: str) -> None:
        raise RuntimeError("管理サービスの起動に失敗: exit=1")

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)
    operations = runner.AgentsOperations(tmp_path)
    with pytest.raises(ValueError, match="管理サービスを起動できない"):
        operations.start("orchestrator:0", _orchestrator_arguments(tmp_path))
    assert operations.send("s", "起こす") == "send_failed"


def test_stop_waits_for_the_kill_longer_than_the_service_does(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """killの子の上限は、管理サービスに待たせる時間より長く、応答を受け取る前に打ち切らない。  pyfltr: allow-comment"""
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
    """照会のエラー本文が、後任の起動の依頼と停止の上限の記録へ伏せて届く。  pyfltr: allow-comment"""
    # 切り詰めの境目に値が掛かっても、伏せる前の断片を残さない。  # pyfltr: allow-comment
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
    """実際の子プロセスが残した結果を、起動したスーパーバイザーからも、起動し直した後からも受け取る。  pyfltr: allow-comment"""
    assert not (storage_locations.home() / "dotfiles").exists(), "更新の対象がなく、すぐに終わる仕事を使う"
    operations = runner.AgentsOperations(tmp_path)
    operations.supervisor_id = "sup"
    operations.start_command("run-1", "dotfiles-update", NOW)
    assert operations._commands["run-1"].wait(timeout=60) == 0  # noqa: SLF001
    finished = supervisor_records.CommandResult(False)
    assert operations.command_result("run-1") == finished
    assert runner.AgentsOperations(tmp_path).command_result("run-1") == finished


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
    """`atk.py`を通らずに始まる定時の点検が、起動の判定まで読んで最後まで動く。  pyfltr: allow-comment"""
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
