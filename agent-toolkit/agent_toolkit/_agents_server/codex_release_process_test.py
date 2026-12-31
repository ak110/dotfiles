from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import sys
from collections.abc import Iterable
from typing import Any

import psutil
import pytest

from agent_toolkit._agents_server import codex as subject
from agent_toolkit._agents_server import codex_rpc
from agent_toolkit._common import process_identity, process_scan, process_tree, session_registry
from agent_toolkit._testing import (
    codex_app_server_support,
    helpers,
    late_descendant,
    legacy_registry,
    manager_conversation,
    process_state,
)
from agent_toolkit._testing.codex_backend_support import _fake_app_server_manager, _wait_terminal

pytestmark = [pytest.mark.usefixtures("codex_stable_plugin_roots"), pytest.mark.usefixtures("own_process_tree")]


@pytest.mark.skipif(os.name == "nt", reason="POSIXのSIGTERM無視と実子孫回収を観測する")
@pytest.mark.timeout(10 + process_tree.RECLAIM_TIMEOUT_SECONDS)
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.cpu_limit(
    3.5,
    reason=("実App Server/MCPの停止とレジストリの整合を実プロセスで確認する。所有スレッド合計CPUのLinux観測最大1.864秒。"),
)
@pytest.mark.usefixtures("subscription_only_backend")
async def test_close_reclaims_app_server_and_mcp_when_reader_and_term_stall(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper = tmp_path / "stubborn_app_server.py"
    wrapper.write_text(
        "import runpy, signal, sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "sys.argv = sys.argv[1:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n",
        encoding="utf-8",
    )
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
        monkeypatch.setattr(
            codex_rpc,
            "APP_SERVER_COMMAND",
            (
                sys.executable,
                str(wrapper),
                str(codex_app_server_support.FAKE_APP_SERVER),
                str(fake.log_path),
            ),
        )
        session_id = (await manager.start("plan", "停止試験", str(tmp_path)))["session_id"]
        await _wait_terminal(manager, session_id, fake)
        server_pid, mcp_pids = fake.server_pid(session_id), fake.mcp_pids(session_id)
        assert fake.alive(server_pid) and mcp_pids
        client = backend._clients[session_id]
        original_reader = client._reader_task
        assert original_reader is not None
        original_reader.cancel()
        await asyncio.gather(original_reader, return_exceptions=True)
        release = asyncio.Event()

        async def stuck_reader() -> None:
            while not release.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()

        reader = asyncio.create_task(stuck_reader())
        client._reader_task = reader
        wait = subject.lifetime.wait_for_shutdown

        async def bounded_wait(tasks: Iterable[asyncio.Task[Any]], *, timeout: float = 15) -> list[Any]:
            return await wait(tasks, timeout=0.05 if timeout == 15 else timeout)

        monkeypatch.setattr(subject.lifetime, "wait_for_shutdown", bounded_wait)
        try:
            await manager_conversation.release(manager, session_id)
            assert not fake.alive(server_pid)
            assert not any(fake.alive(pid) for pid in mcp_pids)
        finally:
            release.set()
            await reader


@pytest.mark.windows
@pytest.mark.parametrize("snapshot_has_child", [False, True] if sys.platform == "win32" else [False])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.cpu_limit(
    2.0,
    reason="実App Serverと短命な親から生じた子の所属回収を、"
    "スナップショットの子の有無で確認する代表2状態。Windows CPU合計0.672秒。",
)
@pytest.mark.usefixtures("subscription_only_backend")
async def test_stop_reclaims_late_descendant_with_short_lived_parent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, snapshot_has_child: bool
) -> None:
    work = tmp_path / "late"
    work.mkdir()
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
        monkeypatch.setattr(
            codex_rpc,
            "APP_SERVER_COMMAND",
            tuple(late_descendant.cli_command(work, str(codex_app_server_support.FAKE_APP_SERVER), str(fake.log_path))),
        )
        session_id = (await manager.start("plan", "停止試験", str(tmp_path)))["session_id"]
        await _wait_terminal(manager, session_id, fake)
        await asyncio.to_thread(late_descendant.wait_spawner, work)
        if sys.platform == "win32":
            spawner = psutil.Process(int((work / "spawner.pid").read_text(encoding="utf-8")))
            client_process = backend._clients[session_id].process
            assert client_process is not None
            ancestors = process_identity.parents(spawner)
            root_index = next(index for index, process in enumerate(ancestors) if process.pid == client_process.pid)
            pins = subject.process_tree.ProcessIdentityPins()
            request.addfinalizer(pins.close)
            for process in ancestors[:root_index]:
                assert pins.retain(process)
            (work / "retain-spawner").touch()
            if snapshot_has_child:
                await asyncio.to_thread(late_descendant.trigger, work)
            # 個別のppid照会はWindowsで全PIDのスナップショットを繰り返す。 pyfltr: allow-comment(外部制約)
            snapshot = process_scan._parent_pids({spawner.pid})
            assert spawner.pid in snapshot
            parent_created = spawner.create_time()
            parent_order = process_identity.start_order(spawner)

            # Windowsは親の終了後もPPIDを書き換えない。 pyfltr: allow-comment(外部制約)
            def started_child(pid: int) -> bool:
                try:
                    return process_identity.start_order(psutil.Process(pid)) >= parent_order
                except psutil.Error:
                    return False

            # Windowsのvenvランチャーがholderの中間に入る場合も、スナップショット上の直接の子を確認する。
            # pyfltr: allow-comment(外部制約)
            snapshot_children = [pid for pid, ppid in snapshot.items() if ppid == spawner.pid and started_child(pid)]
            assert bool(snapshot_children) is snapshot_has_child
            if not snapshot_has_child:
                await asyncio.to_thread(late_descendant.trigger, work)
            holder_pid = int((work / "holder.pid").read_text(encoding="utf-8").split()[0])
            (work / "exit-spawner").touch()
            await asyncio.to_thread(spawner.wait)
            assert not spawner.is_running()

            print(
                f"retention_boundary: parent={spawner.pid} created={parent_created} "
                f"snapshot_children={snapshot_children} holder={holder_pid} parent_gone=true"
            )
        else:
            late_descendant.arm(work, monkeypatch.setattr)
        try:
            await manager_conversation.release(manager, session_id)
        finally:
            await asyncio.to_thread(late_descendant.assert_released, work)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("failure_pending", [False, True])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_force_kill_reclaims_grandchild_and_resumes_thread(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure_pending: bool
) -> None:
    wrapper = tmp_path / "app_server.py"
    ready = tmp_path / "grandchild.pid"
    child = (
        "import pathlib, subprocess, sys; "
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"ready = pathlib.Path({str(ready)!r}); pending = ready.with_suffix('.tmp'); "
        "pending.write_text(str(grandchild.pid)); pending.replace(ready); grandchild.wait()"
    )
    wrapper.write_text(
        "import runpy, subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "sys.argv = sys.argv[1:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n",
        encoding="utf-8",
    )
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, _backend, fake):
        monkeypatch.setattr(
            codex_rpc,
            "APP_SERVER_COMMAND",
            (sys.executable, str(wrapper), str(codex_app_server_support.FAKE_APP_SERVER), str(fake.log_path)),
        )
        session_id = (await manager.start("plan", "実行中の停止", str(tmp_path)))["session_id"]
        try:
            async with asyncio.timeout(30):
                while (published := helpers.read_published(ready)) is None:
                    await asyncio.sleep(0.01)
            grandchild = psutil.Process(int(published))
            server_pid, mcp_pids = fake.server_pid(session_id), fake.mcp_pids(session_id)
            assert server_pid in {parent.pid for parent in grandchild.parents()[1:]}
            child_id = "force-descendant"
            legacy_registry.publish(
                child_id,
                state=legacy_registry.PublicationState.from_status("running", result_available=False),
                engine="claude",
                cwd=str(tmp_path),
                model="haiku",
                effort="low",
                turn_seq=1,
                processes=(
                    process_identity.ProcessIdentity.capture(psutil.Process(server_pid)),
                    process_identity.ProcessIdentity.capture(grandchild),
                ),
            )
            assert session_registry.resolve(child_id).state is session_registry.Resolution.RUNNING
            if failure_pending:
                session = manager.sessions[session_id]
                session.status = "failed"
                session.record_failure_pending_completion()
                assert session.terminal and not session.turn_completed
            result = await manager.kill(session_id, force=True)
            assert result["status"] == "interrupted"
            assert session_registry.resolve(child_id).phase is session_registry.Phase.INFERRED_END
            assert not fake.alive(server_pid) and not any(fake.alive(pid) for pid in mcp_pids)
            assert not grandchild.is_running() or process_state.stopped(grandchild.pid)
        finally:
            monkeypatch.setattr(
                codex_rpc,
                "APP_SERVER_COMMAND",
                (sys.executable, str(codex_app_server_support.FAKE_APP_SERVER), str(fake.log_path)),
            )
        reply = await manager.send_message(session_id, "続行")
        assert reply["delivery"] == "reply_started"
        await _wait_terminal(manager, session_id, fake)
