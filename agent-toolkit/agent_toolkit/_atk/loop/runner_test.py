"""スーパーバイザーの起動し直し、管理サービスの起動待ちの表示、利用上限の待機の記録の振る舞い。  pyfltr: allow-comment

起動し直しはスーパーバイザーの上に残るプロセスの段数を増やさず、公開中の配布物が変わった時だけ起こる。
`os.execv`は偽物で置き換え、渡す引数を確かめる。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import types
from typing import Any, cast

import pytest

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import runner, supervisor_handoff, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import (
    agents_generation_index,
    display_time,
    plugin_environment,
    runtime_environment,
    service_distribution,
    session_registry,
    storage_locations,
)
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import process_loop_snapshot_support, subprocess_diagnostics


class _Restarted(Exception):
    """偽の`os.execv`が呼ばれたことを示す。  pyfltr: allow-comment"""


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動し直しの経路")
def test_restart_argv_bypasses_uv(tmp_path: pathlib.Path) -> None:
    argv = runner.restart_argv(tmp_path, ["wi", "process-loop", "run"])

    # uvを経由すると、置き換わったスーパーバイザーのPIDがuvになる。  # pyfltr: allow-comment
    # 新しいスーパーバイザーはその子になる。  # pyfltr: allow-comment
    assert argv[0] == str(plugin_environment.base_python())
    assert not any(pathlib.Path(part).name in ("uv", "atk", "atk-launcher") for part in argv)
    assert argv[1:] == [
        str(tmp_path / "scripts" / "launch.py"),
        "--prepare-if-missing",
        str(tmp_path / "agent_toolkit" / "atk.py"),
        "wi",
        "process-loop",
        "run",
    ]


def test_run_restarts_in_place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[str]]] = []

    class FakeLoop:
        def __init__(self, directory: pathlib.Path, *, launched_code: bool) -> None:
            del launched_code
            self.directory = directory

        def run(self) -> tuple[int, pathlib.Path | None]:
            return 0, runner._ROOT

    def fake_execv(path: str, argv: list[str]) -> None:
        calls.append((path, list(argv)))
        raise _Restarted

    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(runner, "_Loop", FakeLoop)
    monkeypatch.setattr(runner, "published_root", lambda running: None)
    monkeypatch.setattr(runner.os, "execv", fake_execv)
    monkeypatch.setattr(sys, "argv", ["atk.py", "wi", "process-loop", "run"])
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)

    with pytest.raises(_Restarted):
        runner.run()

    expected = runner.restart_argv(runner._ROOT, ["wi", "process-loop", "run"])
    assert calls == [(expected[0], expected)]
    # 起動し直したスーパーバイザーは、前のプロセスがロックを手放すのを待ってから取る。  # pyfltr: allow-comment
    assert os.environ.pop(runner.RESTARTED_ENV) == "1"


@pytest.mark.skipif(not pathlib.Path("/proc/self/fd").is_dir(), reason="記述子の参照先を/procで読めるOSだけ")
def test_release_inherited_locks(tmp_path: pathlib.Path) -> None:
    with (tmp_path / "env.usage-lock").open("a+b") as lock, (tmp_path / "other").open("a+b") as other:
        os.set_inheritable(lock.fileno(), True)
        os.set_inheritable(other.fileno(), True)

        runner.release_inherited_locks()

        assert not os.get_inheritable(lock.fileno())
        assert os.get_inheritable(other.fileno())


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


@pytest.mark.parametrize("stop_early", [False, True])
def test_supervisor_stays_running_or_stops_on_request_while_foreign_acceptance_is_held(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stop_early: bool
) -> None:
    fake = _FakeSupervisor([])
    directory = tmp_path / "loop"
    directory.mkdir()
    monkeypatch.setattr(runner.sv, "Supervisor", lambda *args, **kwargs: fake)
    monkeypatch.setattr(runner.children, "pin_service_scope", lambda _scope: None)
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(runner, "_CHECK_SECONDS", 4)
    now = 0.0
    checks = []

    def ensure(_session_id: str) -> None:
        checks.append(now)
        if now < 8:
            raise service_distribution.AcceptanceOutsideNamespace("生存する別受付")
        (directory / "stop.json").write_text("{}", encoding="utf-8")

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds
        if stop_early:
            (directory / "stop.json").write_text("{}", encoding="utf-8")

    def step(*_args: object) -> str:
        return "stop"

    monkeypatch.setattr(fake, "step", step)
    monkeypatch.setattr(runner.leases, "reconcile", lambda *_args: None)
    monkeypatch.setattr(runner.children, "ensure_service", ensure)
    monkeypatch.setattr(runner.time, "monotonic", lambda: now)
    monkeypatch.setattr(runner.time, "sleep", sleep)
    assert runner._Loop(directory, launched_code=True).run() == (0, None)
    assert checks == ([0] if stop_early else [0, 4, 8])
    assert capsys.readouterr().out.count("受付を利用できないため、起動できるまで待つ") == 1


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


def test_generation_ignores_tests_and_test_support_but_not_runtime_code(tmp_path: pathlib.Path) -> None:
    """試験補助だけの変更では世代を変えず、実行時に読むコードと手順の変更では変える。  pyfltr: allow-comment"""
    package = tmp_path / "agent_toolkit"
    (package / "_testing").mkdir(parents=True)
    (tmp_path / "skills" / "s").mkdir(parents=True)
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
    (package / "module.py").write_text("A = 1\n", encoding="utf-8")
    (package / "module_test.py").write_text("B = 1\n", encoding="utf-8")
    (package / "_testing" / "support.py").write_text("C = 1\n", encoding="utf-8")
    (tmp_path / "skills" / "s" / "SKILL.md").write_text("手順\n", encoding="utf-8")
    before = runner.generation(tmp_path)

    (package / "_testing" / "support.py").write_text("C = 2\n", encoding="utf-8")
    (package / "module_test.py").write_text("B = 2\n", encoding="utf-8")
    assert runner.generation(tmp_path) == before

    (package / "module.py").write_text("A = 2\n", encoding="utf-8")
    after_code = runner.generation(tmp_path)
    assert after_code != before
    (tmp_path / "skills" / "s" / "SKILL.md").write_text("手順2\n", encoding="utf-8")
    assert runner.generation(tmp_path) != after_code


@pytest.mark.parametrize(
    "changed",
    [
        "agent_toolkit/_agents_server/service.py",
        "agent_toolkit/_hooks/hook.py",
        "scripts/launch.py",
        "scripts/launch.py.lock",
        "hooks/hooks.json",
        "hooks/runtime_restart.ts",
        "mcp.json",
        "agent_toolkit/_atk/serve/static/app.js",
        "skills/s/scripts/tool.py",
        ".claude-plugin/plugin.json",
    ],
)
def test_generation_ignores_version_only_but_changes_with_any_runtime_content(tmp_path: pathlib.Path, changed: str) -> None:
    """版だけが違う配布物では交代させず、後任へ届けるべき実行時の内容が変われば必ず交代させる。  pyfltr: allow-comment"""
    manifest = tmp_path / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    for relative in (
        "agent_toolkit/atk.py",
        "agent_toolkit/_agents_server/service.py",
        "agent_toolkit/_hooks/hook.py",
        "hooks/hooks.json",
        "hooks/runtime_restart.ts",
        "mcp.json",
        "agent_toolkit/_atk/serve/static/app.js",
        "skills/s/scripts/tool.py",
    ):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "launch.py").write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "scripts" / "launch.py.lock").write_text("lock-1\n", encoding="utf-8")
    manifest.write_text('{"version": "1.0.0"}', encoding="utf-8")
    before = runner.generation(tmp_path)

    manifest.write_text('{"version": "1.0.1"}', encoding="utf-8")
    assert runner.generation(tmp_path) == before

    if changed.endswith("plugin.json"):
        manifest.write_text('{"version": "1.0.1", "mcpServers": {}}', encoding="utf-8")
    else:
        (tmp_path / changed).write_text("A = 2\n", encoding="utf-8")
    assert runner.generation(tmp_path) != before


def test_generation_ignores_tests_and_test_helpers(tmp_path: pathlib.Path) -> None:
    """試験・試験補助・キャッシュだけの変更では交代させない。  pyfltr: allow-comment"""
    (tmp_path / "agent_toolkit" / "_testing").mkdir(parents=True)
    (tmp_path / "agent_toolkit" / "atk.py").write_text("A = 1\n", encoding="utf-8")
    before = runner.generation(tmp_path)
    for relative in ("agent_toolkit/atk_test.py", "agent_toolkit/_testing/helper.py", "conftest.py", "hooks/hook.test.ts"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("A = 2\n", encoding="utf-8")
    assert runner.generation(tmp_path) == before


def _loop(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> runner._Loop:
    loop = object.__new__(runner._Loop)
    loop.directory = tmp_path
    loop.supervisor = cast(Any, types.SimpleNamespace(supervisor_id="sup"))
    loop.waiter = cast(Any, types.SimpleNamespace(close=lambda: None))
    loop.host_waiter = cast(Any, types.SimpleNamespace(close=lambda: None))
    loop.stopping = False
    loop.stop_signal = None
    loop.launched_code = False
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    return loop


def test_long_service_wait_is_announced_until_it_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = _loop(tmp_path, monkeypatch)
    monkeypatch.setattr(runner, "_WAIT_NOTICE_SECONDS", 0.01)
    reminded = threading.Event()
    original_print = print

    def ensure_service(_supervisor_id: str) -> None:
        assert reminded.wait()

    def recording_print(*args: object, **kwargs: Any) -> None:
        if args and str(args[0]).startswith("管理サービスの起動を待っている（"):
            reminded.set()
        original_print(*args, **kwargs)

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)
    monkeypatch.setattr("builtins.print", recording_print)
    monkeypatch.setattr(runner, "generation", lambda _root: loop._signal(signal.SIGTERM, None) or "g1")

    assert loop.run() == (0, None)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "管理サービスの起動を確かめている"
    assert any(line.startswith("管理サービスの起動を待っている（") for line in lines[1:])
    assert lines[-2].startswith("スーパーバイザーを起動した（g1、")
    assert lines[-1] == "SIGTERMを受けたためスーパーバイザーを止める"


def test_ctrl_c_during_service_wait_reports_the_wait_and_returns_130(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    register = signal.signal
    prior_int = signal.getsignal(signal.SIGINT)
    prior_term = signal.getsignal(signal.SIGTERM)
    assert prior_int is not None and prior_term is not None
    loop = _loop(tmp_path, monkeypatch)
    monkeypatch.setattr(runner.signal, "signal", register)

    def ensure_service(_supervisor_id: str) -> None:
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)

    try:
        register(signal.SIGINT, signal.default_int_handler)
        assert loop.run() == (130, None)
    finally:
        register(signal.SIGINT, prior_int)
        register(signal.SIGTERM, prior_term)
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1].startswith("管理サービスの起動待ちを中断した（") and lines[-1].endswith("秒経過）")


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


def _distribution(directory: pathlib.Path, version: str) -> pathlib.Path:
    """起動し直しに使うファイルを持つagent-toolkitの配布物を作る。  pyfltr: allow-comment"""
    (directory / ".claude-plugin").mkdir(parents=True)
    (directory / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    for name in ("scripts/launch.py", "scripts/atk.cmd", "agent_toolkit/atk.py", "agent_toolkit/module.py"):
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(f"# {version}\n", encoding="utf-8")
    return directory.resolve()


def _publish(dotfiles: pathlib.Path, release: str) -> None:
    """update-dotfilesと同じ形で、ローカル導入用marketplaceのsourceを配布物へ向ける。  pyfltr: allow-comment"""
    catalog = dotfiles / runner.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    plugins = [
        {"name": "agent-basics", "source": f"./releases/{release}/agent-basics"},
        {"name": "agent-toolkit", "source": f"./releases/{release}/agent-toolkit"},
    ]
    catalog.write_text(json.dumps({"name": "ak110-dotfiles", "plugins": plugins}), encoding="utf-8")


@pytest.fixture(name="dotfiles")
def _dotfiles(tmp_path: pathlib.Path) -> pathlib.Path:
    """作業ツリーと、そこから公開した配布物2つ（aとb）を持つdotfiles。公開中はa。  pyfltr: allow-comment"""
    dotfiles = tmp_path / "dotfiles"
    _distribution(dotfiles / "agent-toolkit", "1.0.0")
    for release in ("a", "b"):
        _distribution(dotfiles / runner.LOCAL_MARKETPLACE / "releases" / release / "agent-toolkit", f"1.0.0.{release}")
    _publish(dotfiles, "a")
    return dotfiles


def _release(dotfiles: pathlib.Path, release: str) -> pathlib.Path:
    return (dotfiles / runner.LOCAL_MARKETPLACE / "releases" / release / "agent-toolkit").resolve()


def test_published_root_is_read_from_the_same_marketplace(dotfiles: pathlib.Path) -> None:
    """作業ツリーと配布物のどちらで動いていても、同じmarketplace.jsonのsourceを返す。  pyfltr: allow-comment"""
    assert runner.published_root((dotfiles / "agent-toolkit").resolve()) == _release(dotfiles, "a")
    assert runner.published_root(_release(dotfiles, "a")) == _release(dotfiles, "a")
    assert runner.published_root(_release(dotfiles, "b")) == _release(dotfiles, "a")


@pytest.mark.parametrize(
    "catalog",
    [
        None,
        "{",
        json.dumps({"plugins": [{"name": "agent-basics", "source": "./releases/a/agent-basics"}]}),
        json.dumps({"plugins": [{"name": "agent-toolkit", "source": "./releases/missing/agent-toolkit"}]}),
    ],
    ids=["no-marketplace", "unreadable", "no-agent-toolkit", "missing-target"],
)
def test_published_root_is_none_when_it_cannot_be_resolved(dotfiles: pathlib.Path, catalog: str | None) -> None:
    path = dotfiles / runner.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json"
    if catalog is None:
        path.unlink()
    else:
        path.write_text(catalog, encoding="utf-8")

    assert runner.published_root((dotfiles / "agent-toolkit").resolve()) is None


class _FakeSupervisor:
    """`step`へ渡された配布物の値を記録し、点検の回数に応じて手元のファイルを変える。  pyfltr: allow-comment"""

    def __init__(self, actions: list[Any]) -> None:
        self.supervisor_id = "supervisor-1"
        self.state = type(
            "State",
            (),
            {
                "pending_handoff": None,
                "orchestrator": None,
                "failure_pause_until": None,
                "launch_wait_until": None,
                "service_scope": "normal",
            },
        )()
        self.retries_at_check_interval = lambda: False
        self.distributions: list[str] = []
        self._actions = actions

    def step(self, now: float, distribution: str) -> str:
        del now
        self.distributions.append(distribution)
        action = self._actions.pop(0) if self._actions else None
        if action is not None:
            action()
        return "continue"


def _run_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, running: pathlib.Path, actions: list[Any], *, launched_code: bool
) -> tuple[pathlib.Path | None, list[str]]:
    """実行中のrootをrunningにして`_Loop.run`を回し、起動し直し先と`step`へ渡した値を返す。  pyfltr: allow-comment"""
    supervisor = _FakeSupervisor(actions)

    class Waiter:
        process = None

        def __init__(self, path: pathlib.Path, *, status_host: str | None = None, retry_absent: bool = True) -> None:
            del path, status_host, retry_absent

        def close(self) -> None:
            pass

    monkeypatch.setattr(runner, "_ROOT", running)
    monkeypatch.setattr(runner.sv, "Supervisor", lambda directory, ops, state_dir, box: supervisor)
    monkeypatch.setattr(runner, "AgentsOperations", lambda directory: type("Ops", (), {"supervisor_id": ""})())
    monkeypatch.setattr(runner.sessions, "Waiter", Waiter)
    monkeypatch.setattr(runner.children, "ensure_service", lambda session_id: None)
    monkeypatch.setattr(runner.children, "_service_scope", None)
    monkeypatch.setattr(runner.leases, "reconcile", lambda session_id, now: None)
    monkeypatch.setattr(runner, "_TICK_SECONDS", 0.0)
    monkeypatch.setattr(runner, "_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(runner, "_GENERATION_SECONDS", 0.0)
    monkeypatch.setattr(runner.signal, "signal", lambda number, handler: None)
    directory = tmp_path / "supervisor"
    directory.mkdir()
    code, target = runner._Loop(directory, launched_code=launched_code).run()
    assert code == 0
    return target, supervisor.distributions


def test_worktree_changes_neither_restart_nor_change_the_distribution(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """公開中の配布物で動くと、作業ツリーへの統合では起動し直さず、`step`へ渡す値も変えない。  pyfltr: allow-comment

    sourceが別の配布物へ変わった時に、その配布物で起動し直す。
    """
    worktree_module = dotfiles / "agent-toolkit" / "agent_toolkit" / "module.py"
    actions = [
        lambda: worktree_module.write_text("# 統合1\n", encoding="utf-8"),
        lambda: (dotfiles / "agent-toolkit" / "scripts" / "launch.py").write_text("# 統合2\n", encoding="utf-8"),
        lambda: _publish(dotfiles, "b"),
    ]

    target, distributions = _run_loop(monkeypatch, tmp_path, _release(dotfiles, "a"), actions, launched_code=False)

    # 起動時の行に実行中のコードの所在を出し、どの配布物で動いているかを確かめられるようにする。  # pyfltr: allow-comment
    assert f"コード {_release(dotfiles, 'a')}、" in capsys.readouterr().out
    assert target == _release(dotfiles, "b")
    assert distributions == [runner.generation(_release(dotfiles, "a"))] * 3
    assert runner.generation(_release(dotfiles, "b")) != distributions[0]


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動し直しの経路")
def test_a_new_published_distribution_restarts_through_its_launcher(dotfiles: pathlib.Path) -> None:
    target = runner.restart_target(_release(dotfiles, "a"), "unused", launched_code=False)
    assert target is None
    _publish(dotfiles, "b")

    target = runner.restart_target(_release(dotfiles, "a"), "unused", launched_code=False)

    assert target == _release(dotfiles, "b")
    argv = runner.restart_argv(target, ["wi", "process-loop", "run"])
    assert argv[1:4] == [
        str(_release(dotfiles, "b") / "scripts" / "launch.py"),
        "--prepare-if-missing",
        str(_release(dotfiles, "b") / "agent_toolkit" / "atk.py"),
    ]


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windowsの起動し直しの経路")
def test_a_new_published_distribution_restarts_through_its_cmd_launcher(dotfiles: pathlib.Path) -> None:
    _publish(dotfiles, "b")

    target = runner.restart_target(_release(dotfiles, "a"), "unused", launched_code=False)

    assert target == _release(dotfiles, "b")
    argv = runner.restart_argv(target, ["wi", "process-loop", "run"])
    assert argv[1:] == ["/d", "/c", str(_release(dotfiles, "b") / "scripts" / "atk.cmd"), "wi", "process-loop", "run"]


def test_launched_code_restarts_only_when_its_own_generation_changes(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--launched-code`では公開中の配布物へ移らず、起動したコードの世代の変化で同じrootへ起動し直す。  pyfltr: allow-comment"""
    worktree = (dotfiles / "agent-toolkit").resolve()
    actions = [
        lambda: _publish(dotfiles, "b"),
        lambda: (worktree / "agent_toolkit" / "module.py").write_text("# 統合\n", encoding="utf-8"),
    ]

    target, distributions = _run_loop(monkeypatch, tmp_path, worktree, actions, launched_code=True)

    assert target == worktree
    assert len(distributions) == 2


def _start(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, running: pathlib.Path, *, launched_code: bool) -> list[str]:
    """`run`を起動し、起動直後のexecvの引数（移らなければ空）を返す。ループには入らない。  pyfltr: allow-comment"""
    calls: list[str] = []

    class FakeLoop:
        def __init__(self, directory: pathlib.Path, *, launched_code: bool) -> None:
            del directory, launched_code

        def run(self) -> tuple[int, pathlib.Path | None]:
            return 0, None

    def fake_execv(path: str, argv: list[str]) -> None:
        del path
        calls.extend(argv)
        raise _Restarted

    monkeypatch.setattr(runner, "_ROOT", running)
    monkeypatch.setattr(runner, "root", lambda: tmp_path / "supervisor")
    monkeypatch.setattr(runner, "_Loop", FakeLoop)
    monkeypatch.setattr(runner.os, "execv", fake_execv)
    argv = ["wi", "process-loop", "run", *(["--launched-code"] if launched_code else [])]
    monkeypatch.setattr(sys, "argv", ["atk.py", *argv])
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)
    with contextlib.suppress(_Restarted):
        assert runner.run(launched_code=launched_code) == 0
    assert runner.RESTARTED_ENV not in os.environ
    return calls


def test_starting_from_the_worktree_moves_to_the_published_distribution(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _start(monkeypatch, tmp_path, (dotfiles / "agent-toolkit").resolve(), launched_code=False)

    assert calls == runner.restart_argv(_release(dotfiles, "a"), ["wi", "process-loop", "run"])


def test_starting_from_the_published_distribution_stays(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _start(monkeypatch, tmp_path, _release(dotfiles, "a"), launched_code=False) == []


def test_starting_without_a_marketplace_stays_on_the_launched_code(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (dotfiles / runner.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json").unlink()

    assert _start(monkeypatch, tmp_path, (dotfiles / "agent-toolkit").resolve(), launched_code=False) == []


def test_starting_with_launched_code_stays_on_the_worktree(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _start(monkeypatch, tmp_path, (dotfiles / "agent-toolkit").resolve(), launched_code=True) == []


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
