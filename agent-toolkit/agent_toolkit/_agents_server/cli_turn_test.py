import asyncio
import json
import os
import pathlib
import sys
from asyncio.subprocess import Process
from textwrap import indent
from typing import TYPE_CHECKING, Any

import psutil
import pytest

from agent_toolkit._agents_server import antigravity, cli_turn, opencode, session_errors, state
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.cli_turn import CliTurnManager
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import process_tree
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._testing import helpers, late_descendant

_ACP_OPEN = """
import json, sys
def acp_open(identifier):
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if method == "session/prompt":
            return request["id"]
        result = {}
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
        elif method == "session/new":
            result = {"sessionId": identifier}
        print(json.dumps({"jsonrpc":"2.0", "id": request["id"], "result": result}), flush=True)
"""


def _acp_update(identifier: str, kind: str, **fields: object) -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": identifier, "update": {"sessionUpdate": kind, **fields}},
    }


@pytest.fixture(autouse=True)
def _use_stub_command_without_credential_check(monkeypatch):
    monkeypatch.setattr(antigravity.AntigravityManager, "prepare_command", CliTurnManager.prepare_command)


@pytest.mark.asyncio
@pytest.mark.parametrize("manager_type", [antigravity.AntigravityManager, opencode.OpenCodeManager], ids=["agy", "opencode"])
async def test_interrupt_during_reply_start_stops_the_new_turn(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, manager_type: type[CliTurnManager]
) -> None:
    script = tmp_path / "reply.py"
    script.write_text(
        _ACP_OPEN
        + "request = acp_open('conv-1')\n"
        + "assert json.loads(sys.stdin.readline())['method'] == 'session/cancel'\n"
        + "print(json.dumps(dict(jsonrpc='2.0', id=request, result=dict(stopReason='cancelled'))))\n"
        if manager_type.INTERACTIVE_STDIO
        else "import sys, time\nsys.stdin.read()\ntime.sleep(600)\n",
        encoding="utf-8",
    )
    preparing = asyncio.Event()
    release = asyncio.Event()

    async def prepare(*_args: Any) -> list[str]:
        preparing.set()
        await release.wait()
        return [sys.executable, str(script)]

    async with manager_type() as manager, asyncio.timeout(20):
        session = SessionState("conv-1", str(tmp_path), engine=manager.ENGINE, status="completed", turn_seq=1)
        manager.sessions[session.session_id] = session
        monkeypatch.setattr(manager, "prepare_command", prepare)
        reply = asyncio.create_task(manager.send_message(session, "次の作業"))
        await preparing.wait()
        starting = tuple(manager._tasks)
        asyncio.get_running_loop().call_soon(release.set)
        await manager.interrupt(session)
        await reply
        assert len(starting) == 1 and session.turn_seq == 2
        assert session.interrupt_requested or session.terminal
        await asyncio.wait(starting)
        assert session.status == "interrupted" and not manager._processes


@pytest.mark.asyncio
async def test_release_stops_all_tasks_of_the_same_session_only() -> None:
    async with antigravity.AntigravityManager() as manager:
        session = SessionState("switch", ".", engine="agy")
        first, second, other = [asyncio.create_task(asyncio.Event().wait()) for _ in range(3)]
        manager._task_sessions.update({first: "switch", second: "switch", other: "another"})
        manager._tasks.update(manager._task_sessions)
        await manager.release_session(session)
        assert first.cancelled() and second.cancelled() and not other.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["release", "close"])
async def test_failed_task_is_reported_only_by_the_first_stop(stop: str) -> None:
    async def fail() -> None:
        raise RuntimeError("後始末に失敗")

    async with antigravity.AntigravityManager() as manager:
        session = SessionState("failed", ".", engine="agy")
        task = asyncio.create_task(fail())
        manager._tasks.add(task)
        manager._task_sessions[task] = session.session_id
        await asyncio.wait({task})
        with pytest.raises(RuntimeError, match="後始末に失敗"):
            await (manager.release_session(session) if stop == "release" else manager.close())
        await manager.release_session(session)
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("manager_type", [antigravity.AntigravityManager, opencode.OpenCodeManager], ids=["agy", "opencode"])
@pytest.mark.parametrize("final_lf", [True, False], ids=["lf", "eof"])
async def test_large_jsonl_event_is_preserved_through_backend(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    manager_type: type[CliTurnManager],
    final_lf: bool,
) -> None:
    full_body = "資料の全文開始\n" + "日本語の規範本文。\n" * 10_000 + "資料の全文終了"
    final_message = "状態: completed\n結果: 全文を確認した"
    agy = manager_type is antigravity.AntigravityManager
    if agy:
        events = [
            _acp_update("large-conversation", "tool_call_update", status="failed", rawOutput=full_body),
            _acp_update("large-conversation", "agent_message_chunk", content={"type": "text", "text": final_message}),
            {"jsonrpc": "2.0", "id": 5, "result": {"stopReason": "end_turn"}},
        ]
    else:
        events = [
            {"type": "step_start", "sessionID": "large-conversation"},
            {
                "type": "tool_use",
                "sessionID": "large-conversation",
                "part": {"tool": "read_file", "state": {"status": "completed", "output": full_body}},
            },
            {"type": "text", "sessionID": "large-conversation", "part": {"text": final_message}},
        ]
    lines = [json.dumps(event, ensure_ascii=False).encode() for event in events]
    assert len(lines[0 if agy else 1]) > 64 * 1024
    data = tmp_path / "events.jsonl"
    data.write_bytes(b"\n".join(lines) + (b"\n" if final_lf else b""))
    emitter = tmp_path / "emit.py"
    emitter.write_text(
        (_ACP_OPEN + 'assert acp_open("large-conversation") == 5\n' if agy else "")
        + "import pathlib, sys\nsys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(manager_type, "build_command", staticmethod(lambda *_args: [sys.executable, str(emitter), str(data)]))
    monkeypatch.setattr(manager_type, "system_prompt", staticmethod(lambda _kind: "受入の固定入力"))
    condition = asyncio.Condition()
    log_directory = tmp_path / "logs"
    async with manager_type(condition=condition, log_directory=log_directory) as manager:
        session = await manager.start("固定入力", str(tmp_path), "test-model", "low")
        async with condition:
            await condition.wait_for(lambda: session.terminal)
        assert session.status == "completed", session.error
        assert session.agent_message == final_message
    records = [json.loads(line) for line in (log_directory / "large-conversation.jsonl").read_text().splitlines()]
    observed = [
        {key: value for key, value in record.items() if key != "timestamp"}
        for record in records
        if record.get("type") != "agent_toolkit_input" and record.get("method") != "session/ready"
    ]
    assert observed == events


@pytest.mark.skipif(os.name == "nt", reason="POSIXのTERM無視と別プロセスグループの実子孫を観測する")
@pytest.mark.parametrize("manager_type", [antigravity.AntigravityManager, opencode.OpenCodeManager], ids=["agy", "opencode"])
@pytest.mark.asyncio
async def test_close_reclaims_descendants_when_kill_wait_stalls(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    manager_type: type[CliTurnManager],
) -> None:
    script = tmp_path / "runtime.py"
    startup = (
        indent(_ACP_OPEN + "acp_open('shutdown')\n", "    ")
        if manager_type is antigravity.AntigravityManager
        else f"    print({json.dumps(json.dumps({'type': 'step_start', 'sessionID': 'shutdown'}))}, flush=True)\n"
    )
    script.write_text(
        "import json, os, pathlib, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "directory = pathlib.Path(sys.argv[1])\n"
        "leaf = len(sys.argv) > 2\n"
        "ready = directory / ('leaf.pid' if leaf else 'runtime.pid')\n"
        "pending = ready.with_suffix('.tmp')\n"
        "pending.write_text(str(os.getpid()))\n"
        "pending.replace(ready)\n"
        "if not leaf:\n"
        "    subprocess.Popen([sys.executable, __file__, str(directory), 'leaf'],\n"
        "        stdout=subprocess.DEVNULL, start_new_session=True)\n"
        + startup
        + late_descendant.held_source(tmp_path / "runtime.release"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        manager_type, "build_command", staticmethod(lambda *_args: [sys.executable, str(script), str(tmp_path)])
    )
    monkeypatch.setattr(manager_type, "system_prompt", staticmethod(lambda _kind: "停止試験"))
    monkeypatch.setattr(cli_turn, "_STOP_TIMEOUT", 0.05)
    monkeypatch.setattr(cli_turn, "_child_env", lambda _owner, _prompt: dict(os.environ))
    targets: list[psutil.Process] = []
    async with manager_type(condition=asyncio.Condition(), log_directory=tmp_path / "logs") as manager:
        try:
            await manager.start("停止試験", str(tmp_path), "test-model", "low")

            async def read_pid(name: str) -> int:
                while (published := helpers.read_published(tmp_path / name)) is None:
                    await asyncio.sleep(0.01)
                return int(published)

            async with asyncio.timeout(30):
                runtime_pid = await read_pid("runtime.pid")
                leaf_pid = await read_pid("leaf.pid")
            targets = [psutil.Process(runtime_pid), *process_tree.collect_descendants(runtime_pid)]
            assert leaf_pid in {target.pid for target in targets}
            wait = Process.wait
            calls: list[int] = []

            async def stalled_wait(process: Process) -> int:
                if process.pid == runtime_pid:
                    calls.append(process.pid)
                    await asyncio.Event().wait()
                return await wait(process)

            monkeypatch.setattr(Process, "wait", stalled_wait)
            await asyncio.wait_for(manager.close(), 15)

            assert all(
                not target.is_running() or target.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD) for target in targets
            )
        finally:
            await asyncio.to_thread(process_tree.reclaim_processes, targets, timeout=0.5)


@pytest.mark.cpu_limit(
    6.5, reason="実OSで列挙後に生まれた子孫の回収とファイル解放を確認する最小の親子構成（Windows CI CPU合計2.985秒）"
)
@pytest.mark.windows
@pytest.mark.asyncio
async def test_close_reclaims_descendant_started_after_first_listing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tmp_path / "runtime.py"
    runtime.write_text(
        f"print({json.dumps({'type': 'step_start', 'sessionID': 'late'})!r}, flush=True)\n"
        + late_descendant.held_source(tmp_path / "runtime.release"),
        encoding="utf-8",
    )
    command = late_descendant.cli_command(tmp_path, str(runtime))
    monkeypatch.setattr(opencode.OpenCodeManager, "build_command", staticmethod(lambda *_args: command))
    monkeypatch.setattr(opencode.OpenCodeManager, "system_prompt", staticmethod(lambda _kind: "停止試験"))
    monkeypatch.setattr(cli_turn, "_child_env", lambda _owner, _prompt: dict(os.environ))
    async with opencode.OpenCodeManager(condition=asyncio.Condition(), log_directory=tmp_path / "logs") as manager:
        await manager.start("停止試験", str(tmp_path), "test-model", "low")
        await asyncio.to_thread(late_descendant.wait_spawner, tmp_path)
        late_descendant.arm(tmp_path, monkeypatch.setattr)
        await asyncio.wait_for(manager.close(), 60)
    late_descendant.assert_released(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["bookkeeping-error", "cancelled"])
async def test_start_returns_failed_session_when_bookkeeping_after_init_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    emitter = tmp_path / "emit.py"
    emitter.write_text(_ACP_OPEN + "acp_open('after-init')\n", encoding="utf-8")
    monkeypatch.setattr(
        antigravity.AntigravityManager, "build_command", staticmethod(lambda *_args: [sys.executable, str(emitter)])
    )
    monkeypatch.setattr(antigravity.AntigravityManager, "system_prompt", staticmethod(lambda _kind: "開始試験"))

    entered = asyncio.Event()

    async def failing_attach(_session: SessionState, _pid: int | None) -> None:
        if cancel:
            entered.set()
            await asyncio.Future()
        raise OSError("実行プロセスを記録できない")

    monkeypatch.setattr(SessionState, "attach_executor_async", failing_attach)
    async with antigravity.AntigravityManager() as manager:
        if cancel:
            request = asyncio.create_task(manager.start("開始試験", str(tmp_path), "test-model", "low"))
            await entered.wait()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            session = manager.sessions["after-init"]
        else:
            session = await manager.start("開始試験", str(tmp_path), "test-model", "low")
    assert session.session_id == "after-init"
    assert session.status == "failed"
    expected = "初期化の受付確定前" if cancel else "実行プロセスを記録できない"
    assert session.error is not None and expected in session.error["message"]


@pytest.mark.asyncio
async def test_send_message_fails_when_next_turn_cannot_launch(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first_result = "状態: completed\n結果: 初回の結果"
    update = _acp_update("next-turn", "agent_message_chunk", content={"type": "text", "text": first_result})
    emitter = tmp_path / "emit.py"
    emitter.write_text(
        _ACP_OPEN
        + "if (request := acp_open('next-turn')) is not None:\n"
        + f"    print({json.dumps(update, ensure_ascii=False)!r}, flush=True)\n"
        + "    print(json.dumps({'jsonrpc':'2.0','id':request,'result':{'stopReason':'end_turn'}}), flush=True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        antigravity.AntigravityManager, "build_command", staticmethod(lambda *_args: [sys.executable, str(emitter)])
    )
    monkeypatch.setattr(antigravity.AntigravityManager, "system_prompt", staticmethod(lambda _kind: "継続試験"))
    workdir = tmp_path / "work"
    workdir.mkdir()
    condition = asyncio.Condition()
    async with antigravity.AntigravityManager(condition=condition) as manager, asyncio.timeout(20):
        session = await manager.start("初回", str(workdir), "test-model", "low")
        async with condition:
            await condition.wait_for(lambda: session.terminal)
        assert (session.status, session.agent_message) == ("completed", first_result), session.error
        workdir.rmdir()
        with pytest.raises(session_errors.DelegateBackendError, match="failed to start") as raised:
            await manager.send_message(session, "次の指示")
        assert session_errors.start_not_created_evidence(raised.value) is not None
    assert session.turn_seq == 1
    assert (session.status, session.agent_message, session.error) == ("completed", first_result, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stderr",
    [
        pytest.param(b"x" * 3960 + b" https://" + b"A" * 45 + b"@example.org\n" + b"normal\n" * 2000, id="secret-at-limit"),
        pytest.param(b"backend initialization failed", id="short"),
        pytest.param(("診" * 2500).encode(), id="multibyte"),
        pytest.param(b"x" * 8000, id="one-line-over-limit"),
    ],
)
async def test_failed_child_reports_redacted_bounded_stderr(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, stderr: bytes
) -> None:
    secret_line = "x" * 180 + " https://" + "A" * 45 + "@example.org"
    emitter = tmp_path / "emit.py"
    emitter.write_text(
        "import pathlib, sys\n"
        f"print({secret_line!r}, flush=True)\n"
        "sys.stderr.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())\n"
        "sys.stderr.flush()\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    data = tmp_path / "stderr.bin"
    data.write_bytes(stderr)
    command = [sys.executable, str(emitter), str(data)]
    monkeypatch.setattr(opencode.OpenCodeManager, "build_command", staticmethod(lambda *_args: command))
    monkeypatch.setattr(opencode.OpenCodeManager, "system_prompt", staticmethod(lambda _kind: "失敗試験"))
    condition = asyncio.Condition()
    with caplog.at_level("DEBUG", logger="agent-toolkit.agents-server.cli-turn"):
        async with opencode.OpenCodeManager(condition=condition, log_directory=tmp_path / "logs") as manager:
            with pytest.raises(session_errors.DelegateBackendError, match="ended before the init event") as raised:
                await manager.start("失敗試験", str(tmp_path), "test-model", "low")

    assert session_errors.start_not_created_evidence(raised.value) is not None
    saved = str(raised.value).split("stderr=", 1)[1]
    assert "A" * 10 not in redact_secrets(saved)
    assert len(saved.encode()) <= 4000
    if len(stderr) < 4000:
        assert saved == stderr.decode()
    if stderr == b"x" * 8000:
        assert saved == "x" * 4000
    assert caplog.records
    assert all("A" * 10 not in redact_secrets(record.getMessage()) for record in caplog.records)


if TYPE_CHECKING:

    def _turn_contract(session: SessionState) -> None:
        cli_turn.finalize_turn(session, {"status": "completed", "agent_message": "完了", "error": None})
        cli_turn.finalize_turn(session, {"status": "failed", "agent_message": "", "error": {"message": "拒否"}})
        cli_turn.finalize_turn(session, {"status": "interrupted", "agent_message": "", "error": None})
        cli_turn.finalize_turn(session, {"status": "completed", "agent_message": ""})  # ty: ignore[invalid-argument-type, missing-typed-dict-key]
        cli_turn.finalize_turn(session, {"status": "unknown", "agent_message": "", "error": None})  # ty: ignore[invalid-argument-type]


def _held_session(manager: Any, engine: str | None = None) -> SessionState:
    session = SessionState(session_id="conv-1", cwd=".", engine=engine or manager.ENGINE, status="completed", turn_seq=1)
    session.live_child_session_ids.add("child")
    session.agent_message = "待機中: child"
    cli_turn.hold_for_children(session)
    assert session.awaiting_auto_resume and not session.terminal
    manager.sessions[session.session_id] = session
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("manager_type", [antigravity.AntigravityManager, opencode.OpenCodeManager], ids=["agy", "opencode"])
async def test_overlapping_followup_leaves_the_turn_started_by_the_first_one(manager_type: type[CliTurnManager]) -> None:
    async with manager_type() as manager:
        session = _held_session(manager)
        async with session.turn_control_lock:
            late = asyncio.create_task(manager.send_message(session, "重なった追送"))
            while not session.turn_control_lock._waiters:
                await asyncio.sleep(0)
            assert session.awaiting_auto_resume, "ロックを得る前に保留を確定しない"
            session.clear_hold()
            session.turn_seq = 2
            state.initialize_turn(session)
            session.status = "running"
        with pytest.raises(ValueError, match="has not finished"):
            await late
        assert (session.turn_seq, session.status, session.awaiting_auto_resume) == (2, "running", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True], ids=["before-turn", "after-turn"])
async def test_failed_followup_restores_the_hold_only_before_the_next_turn(
    monkeypatch: pytest.MonkeyPatch, started: bool
) -> None:
    async with antigravity.AntigravityManager() as manager:
        session = _held_session(manager)
        session.record_child_completion("ended")

        async def fail(*_args: object, turn_seq: int, **_kwargs: object) -> SessionState:
            if started:
                session.turn_seq = turn_seq
                state.initialize_turn(session)
                session.status = "failed"
            raise RuntimeError("開始の失敗")

        monkeypatch.setattr(manager, "_start_turn", fail)
        with pytest.raises(RuntimeError, match="開始の失敗"):
            await manager.send_message(session, "追送")
        expected = (2, "failed", False) if started else (1, "running", True)
        assert (session.turn_seq, session.status, session.awaiting_auto_resume) == expected
        assert started or (session.live_child_session_ids, session.terminal_child_session_ids) == ({"child"}, {"ended"})


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["agy", "opencode", "codex"])
@pytest.mark.parametrize("taken_by", ["followup", "interrupt"])
async def test_auto_resume_leaves_a_turn_changed_while_it_waited(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, taken_by: str, engine: str
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = manager._backend(engine)
        session = _held_session(backend, engine)
        session.cwd = str(tmp_path)
        session.live_child_session_ids.clear()
        session.record_child_completion("child")

        async def unexpected(*_args: object, **_kwargs: object) -> SessionState:
            raise AssertionError("別の操作が決めた後に自動再開した")

        monkeypatch.setattr(backend, "_start_reply_locked" if engine == "codex" else "_start_turn", unexpected)
        async with session.turn_control_lock:
            resume = asyncio.create_task(manager._advance_child_session_wait(session))
            while not session.turn_control_lock._waiters:
                assert not resume.done()
                await asyncio.sleep(0.01)
            session.clear_hold()
            if taken_by == "followup":
                session.turn_seq = 2
                state.initialize_turn(session)
                session.status = "running"
            else:
                session.status = "interrupted"
        await resume
        expected = (2, "running") if taken_by == "followup" else (1, "interrupted")
        assert (session.turn_seq, session.status, session.error) == (*expected, None)
