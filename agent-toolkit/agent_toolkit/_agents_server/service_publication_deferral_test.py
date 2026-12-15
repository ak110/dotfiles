# 受理済みのturnが終わらない旧世代からの公開を、実プロセスの旧世代で検証する。  pyfltr: allow-comment

import asyncio
import contextlib
import json
import logging
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server import service_rpc, service_transport, wait_journal
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_publication_test import (
    _OWNED,
    _PARENT,
    _SESSION,
    _isolated_directory,
    _launch_generation_process,
    _launch_previous_generation,
    _start_generation,
    _wait_for_child_file,
    _wait_for_discovery,
)
from agent_toolkit._common import agents_generation_index, service_distribution, session_registry
from agent_toolkit._testing import subprocess_diagnostics

pytestmark = [pytest.mark.windows, pytest.mark.timeout(20)]
_LOG = logging.getLogger(__name__)


@pytest.mark.usefixtures("agents_server_isolation", "_owner_session_environment")
@pytest.mark.asyncio
async def test_publication_deferred_by_unfinished_turn_keeps_previous_owner_and_succeeds_after_turn(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受理済みの新turnが終わらない旧世代からの公開は、準備を取り消して旧世代の受付を保ち、turnの終了後の再試行で成立する。

    pyfltr: allow-comment

    2026-11-29に旧世代2.320.0で起動が約75分止まり、候補2.322.0はready=falseのまま残った。
    修正前は、旧世代の準備が静止を待つ間、後続の起動も公開も応答を待ち続けた。
    """
    directory = _isolated_directory(tmp_path, monkeypatch)
    registry = GenerationRegistry(directory)
    processes: list[subprocess.Popen] = []
    stop = asyncio.Event()
    serving = None
    try:
        old = await _launch_previous_generation(tmp_path, directory, "COMPLETED", processes, mode="hold_turn")
        await _wait_for_child_file(tmp_path / "turn-held", processes[0])
        registry.reserve("new", tmp_path / "new", "1.0.1")
        serving, new = await _start_generation(directory, "new", stop)
        deliver = service_rpc.request
        sent: list[str] = []

        async def request(target: dict[str, Any], operation: str, arguments: dict, **kwargs: Any) -> Any:
            sent.append(operation)
            return await deliver(target, operation, arguments, **kwargs)

        monkeypatch.setattr(service_rpc, "request", request)
        async with asyncio.timeout(60):
            with pytest.raises(service_rpc.HandoverDeferred, match=r"準備の取消: (aborted|released)") as deferred:
                await deliver(new, "publish", {})
            assert "静止を待たせた操作: held" in str(deferred.value)
            assert deferred.value.next_action is not None and "現行の受付先をそのまま使う" in deferred.value.next_action
            assert "commit_update" not in sent and "abort_update" in sent
            await _wait_for_child_file(tmp_path / "later-admitted", processes[0])
            current = registry.current()
            assert current is not None and current["generation"] == "old"
            assert await deliver(old, "owns", _OWNED)
            assert not await deliver(new, "owns", _OWNED)

            (tmp_path / "finish-hold").touch()
            accepted = await deliver(new, "publish", {})
            assert accepted["generation"] == "new"
            assert await asyncio.to_thread(processes[0].wait, 30) == 0
            processes.pop()
            assert await deliver(new, "owns", _OWNED)
            assert registry.retired("old", old["process"])
    finally:
        stop.set()
        if serving is not None:
            await asyncio.gather(serving, return_exceptions=True)
        for process in processes:
            process.kill()
            process.wait()


@pytest.mark.usefixtures("agents_server_isolation", "_owner_session_environment")
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_new_public_receiver_shows_record_when_old_live_owner_cannot_move(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(service_distribution.SCOPE_ENV, "read-old-owner")
    directory = _isolated_directory(tmp_path, monkeypatch)
    registry = GenerationRegistry(directory)
    processes: list[subprocess.Popen] = []
    stop = asyncio.Event()
    serving = None
    state_root = directory.parent.parent
    try:
        old = await _launch_previous_generation(tmp_path, directory, "IN_PROGRESS", processes, mode="move_refused")
        assert await service_rpc.request(old, "owns", _OWNED)
        registry.reserve("new", tmp_path / "new", "1.0.1")
        serving, new = await _start_generation(directory, "new", stop)
        assert (await service_rpc.request(new, "publish", {}))["generation"] == "new"
        snapshot = session_registry.resolve(_SESSION, state_root=state_root, include_recorded_at=True)
        assert snapshot.owner_root_session_id == _PARENT
        assert snapshot.server_instance == old["server_instance"]
        assert (
            ownership.move(_SESSION, previous=_PARENT, successor="successor", source=(_PARENT, "root.json"), root=state_root)
            is not None
        )

        root = tmp_path / "forwarder"
        (root / "agent_toolkit").mkdir(parents=True)
        (root / ".claude-plugin").mkdir()
        (root / ".claude-plugin" / "plugin.json").write_text('{"version":"1.0.0"}', encoding="utf-8")

        def parameters(authority: str) -> StdioServerParameters:
            return StdioServerParameters(
                command=sys.executable,
                args=[
                    "-c",
                    "import pathlib, sys; from agent_toolkit._agents_server.service_forward import forward; "
                    "raise SystemExit(forward(root=pathlib.Path(sys.argv[1])))",
                    str(root),
                ],
                cwd=tmp_path,
                env={**os.environ, "CLAUDE_CODE_SESSION_ID": authority},
            )

        async with stdio_client(parameters("stranger")) as streams, ClientSession(*streams) as client:
            await client.initialize()
            denied = await client.call_tool("show", {"session_id": _SESSION})
            assert denied.is_error and "status_source" not in (denied.structured_content or {})
        async with stdio_client(parameters("successor")) as streams, ClientSession(*streams) as client:
            await client.initialize()
            shown = await client.call_tool("show", {"session_id": _SESSION})
            assert not shown.is_error and shown.structured_content is not None
            assert shown.structured_content["status_source"] == "registry"
            assert snapshot.recorded_at is not None and shown.structured_content["updated_at"] == snapshot.recorded_at
            assert shown.structured_content["owner_server_instance"] == old["server_instance"]
            assert shown.structured_content["queried_server_instance"] == new["server_instance"]
            rejected = await client.call_tool("send_message", {"session_id": _SESSION, "prompt": "未配送"})
            assert rejected.is_error and "未配送" in str(rejected.content)
        assert service_transport.process_alive(old["process"])
        assert await service_rpc.request(old, "owns", _OWNED)
        assert not await service_rpc.request(new, "owns", _OWNED)
    finally:
        stop.set()
        if serving is not None:
            await asyncio.gather(serving, return_exceptions=True)
        for process in processes:
            process.kill()
            process.wait()


@pytest.mark.usefixtures("agents_server_isolation", "_owner_session_environment")
@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_publication_keeps_delivered_turn_and_steering_with_previous_owner(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    await _check_delivered_turn(tmp_path, monkeypatch, legacy=legacy, diagnose_timeout=True)


@pytest.mark.usefixtures("agents_server_isolation", "_owner_session_environment")
@pytest.mark.asyncio
@pytest.mark.parametrize("registration", ["replaced", "missing"])
async def test_displaced_previous_owner_finishes_and_releases_delivered_turn(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, registration: str
) -> None:
    await _check_delivered_turn(tmp_path, monkeypatch, legacy=False, registration=registration, diagnose_timeout=True)


@pytest.mark.usefixtures("agents_server_isolation", "_owner_session_environment")
@pytest.mark.asyncio
async def test_stop_reaches_unindexed_live_owner_only_after_collection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(service_distribution.SCOPE_ENV, "stop-old-owner")
    directory = _isolated_directory(tmp_path, monkeypatch)
    registry = GenerationRegistry(directory)
    processes: list[subprocess.Popen] = []
    stop = asyncio.Event()
    serving = None
    caller = {"environment": {**os.environ, "CODEX_THREAD_ID": _PARENT}, "cwd": str(tmp_path), "connection_id": "stop"}

    async def call(target: dict[str, Any], name: str) -> dict:
        return await service_rpc.request(
            target,
            "public_call",
            {"caller": caller, "params": {"name": name, "arguments": {"session_id": _SESSION}}},
        )

    try:
        old = await _launch_previous_generation(tmp_path, directory, "IN_PROGRESS", processes, mode="stop_recovery")
        registry.reserve("new", tmp_path / "new", "1.0.1")
        serving, new = await _start_generation(directory, "new", stop)
        assert (await service_rpc.request(new, "publish", {}))["generation"] == "new"
        with agents_generation_index.locked_index(directory) as data:
            data["generations"].pop("old")
            (directory / "old.json").unlink()
        assert await service_rpc.request(old, "owns", _OWNED)
        released = tmp_path / "released-session"
        running = await call(new, "stop")
        assert running.get("isError") and "未回収" in str(running) and not released.exists(), running
        (tmp_path / "finish-turn").touch()
        await _wait_for_child_file(tmp_path / "terminal-result", processes[0])
        uncollected = await call(new, "stop")
        assert uncollected.get("isError") and "未回収" in str(uncollected) and not released.exists(), uncollected
        consumed = await asyncio.to_thread(
            subprocess_diagnostics.run_with_timeout_diagnostics,
            [sys.executable, "-m", "agent_toolkit.atk", "agents", "wait"],
            env={**caller["environment"], "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
            cwd=tmp_path,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
            check=False,
            diagnose=lambda: subprocess_diagnostics.agents_state_snapshot(
                tmp_path / "state", parent=_PARENT, session_id=_SESSION, processes=processes
            ),
        )
        assert consumed.returncode == 0 and isinstance(consumed.stdout, str) and "回収する終了結果" in consumed.stdout, (
            consumed.stdout,
            consumed.stderr,
        )
        assert await service_rpc.request(old, "owns", _OWNED) and not await service_rpc.request(new, "owns", _OWNED)
        (tmp_path / "fail-stop-sync").touch()
        incomplete = await call(new, "stop")
        assert incomplete.get("isError") and "同期だけを再試行" in str(incomplete), incomplete
        assert released.read_text(encoding="utf-8").splitlines() == [_SESSION]
        stopped = await call(new, "stop")
        assert not stopped.get("isError"), stopped
        repeated = await call(new, "stop")
        assert not repeated.get("isError"), repeated
        assert released.read_text(encoding="utf-8").splitlines() == [_SESSION]
        assert processes[0].poll() is None and "old" not in registry.generations()
        assert await service_rpc.request(old, "owns", {**_OWNED, "session_id": "other-child"})
    finally:
        stop.set()
        if serving is not None:
            await asyncio.gather(serving, return_exceptions=True)
        for process in processes:
            process.kill()
            process.wait()


async def _hold_earlier_generation(
    directory: pathlib.Path, tmp_path: pathlib.Path, registry: GenerationRegistry, children: list[subprocess.Popen]
) -> dict[str, Any]:
    script = tmp_path / "earlier.py"
    script.write_text(
        "import asyncio, pathlib, sys\n"
        "from agent_toolkit._agents_server import service\n"
        "pathlib.Path(__file__).with_suffix('.ready').touch()\n"
        "asyncio.run(service.run(pathlib.Path(sys.argv[1]), 'earlier'))\n",
        encoding="utf-8",
    )
    registry.reserve("earlier", tmp_path / "earlier", "0.9.0")
    process = await _launch_generation_process(script, [str(directory)], tmp_path, children)
    target = await _wait_for_discovery(directory, "earlier", process)
    registry.publish("earlier", endpoint=target["endpoint"], process=target["process"])
    return target


async def _check_delivered_turn(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    legacy: bool,
    registration: str | None = None,
    diagnose_timeout: bool = False,
) -> None:
    started = time.monotonic()
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")

    def phase(target: str) -> None:
        if diagnose_timeout:
            _LOG.info(
                "旧世代の作業保持: worker=%s legacy=%s await=%s elapsed=%.3fs",
                worker,
                legacy,
                target,
                time.monotonic() - started,
            )

    # pyfltr: allow-comment 配布物の照合ではなく、同じ隔離サービス内の世代交代を検証する。
    monkeypatch.setenv(service_distribution.SCOPE_ENV, "publication-deferral")
    directory = _isolated_directory(tmp_path, monkeypatch)
    registry = GenerationRegistry(directory)
    processes: list[subprocess.Popen] = []
    stop = asyncio.Event()
    serving = None
    wait_cli = None
    earlier_children: list[subprocess.Popen] = []
    earlier_connection = contextlib.ExitStack()
    try:
        if registration == "missing":
            earlier = await _hold_earlier_generation(directory, tmp_path, registry, earlier_children)
            earlier_peer = earlier_connection.enter_context(service_transport.connect(earlier["endpoint"], earlier["process"]))
            service_transport.send(
                earlier_peer, {"environment": dict(os.environ), "cwd": str(tmp_path), "connection_id": "earlier-connection"}
            )
            assert earlier_peer.poll(5) and service_transport.receive(earlier_peer) == {"ready": True, "protocol": 1}
        phase("旧サービス起動")
        old = await _launch_previous_generation(
            tmp_path, directory, "IN_PROGRESS", processes, mode="legacy_observation" if legacy else "observe_delivered"
        )
        phase("旧側turn保留の印")
        await _wait_for_child_file(tmp_path / "turn-held", processes[0])
        registry.reserve("new", tmp_path / "new", "1.0.1")
        phase("新サービス起動")
        serving, new = await _start_generation(directory, "new", stop)
        environment = {
            "CODEX_THREAD_ID": _PARENT,
            service_distribution.SCOPE_ENV: os.environ[service_distribution.SCOPE_ENV],
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "LOCALAPPDATA": str(tmp_path / "state"),
        }
        caller = {
            "environment": environment,
            "cwd": str(tmp_path),
            "connection_id": "observation",
            "credit_shortages": {},
        }

        wait_setup = ""
        if registration == "missing":
            # pyfltr: allow-comment 先々代も起動する移譲試験では、案内記録の可視性を確かめ、物理媒体への同期速度は測らない。
            wait_setup = (
                "from unittest.mock import Mock; "
                "from agent_toolkit._agents_server import wait_journal; "
                "wait_journal.os = Mock(wraps=wait_journal.os); wait_journal.os.fsync.return_value = None; "
            )
        # pyfltr: allow-comment CLIの読み込みを世代交代と並行させ、所有移行が済むまでは待ち操作を呼び出さない。
        wait_cli = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"{wait_setup}from agent_toolkit import atk; input(); atk.main(['agents', 'wait'])",
            ],
            env={**os.environ, **environment},
            cwd=tmp_path,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        steer = {"session_id": _SESSION, "prompt": "確認中の指示"}

        async def steer_cli() -> None:
            cli = await asyncio.to_thread(
                subprocess_diagnostics.run_with_timeout_diagnostics,
                [sys.executable, "-m", "agent_toolkit.atk", "agents", "send-message", "--arguments", json.dumps(steer)],
                env={**os.environ, **environment},
                cwd=tmp_path,
                capture_output=True,
                encoding="utf-8",
                timeout=15,
                check=False,
                diagnose=lambda: subprocess_diagnostics.agents_state_snapshot(
                    tmp_path / "state", parent=_PARENT, session_id=_SESSION, processes=processes
                ),
            )
            assert cli.returncode == 0 and isinstance(cli.stdout, str) and "steered" in cli.stdout, (cli.stdout, cli.stderr)

        async def show_running(target: dict[str, Any]) -> None:
            phase(f"{target['generation']}への状態照会")
            show = await service_rpc.request(
                target,
                "public_call",
                {"caller": caller, "params": {"name": "show", "arguments": {"session_id": _SESSION}}},
            )
            assert not show.get("isError") and show["structuredContent"]["status"] == "running", show

        async def shared_operations(target: dict[str, Any]) -> None:
            await show_running(target)
            phase(f"{target['generation']}受付時の追送RPC")
            result = await service_rpc.request(
                target, "public_call", {"caller": caller, "params": {"name": "send_message", "arguments": steer}}
            )
            assert not result.get("isError") and result["structuredContent"]["delivery"] == "steered", result

        async with asyncio.timeout(30):
            await shared_operations(old)
            if legacy:
                phase("旧側がturn保留中の公開")
                with pytest.raises(service_rpc.HandoverDeferred, match="静止を待たせた操作: held"):
                    await service_rpc.request(new, "publish", {})
                current = registry.current()
                assert current is not None and current["generation"] == "old"
                await shared_operations(old)
                # pyfltr: allow-comment 旧側が最初の準備の取消後に期限を既定へ戻す（後続turnの受付）まで待つ。
                await _wait_for_child_file(tmp_path / "later-admitted", processes[0])
                (tmp_path / "finish-hold").touch()
            phase("新世代の公開")
            assert (await service_rpc.request(new, "publish", {}))["generation"] == "new"
            assert not (tmp_path / "finish-turn").exists() and service_transport.process_alive(old["process"])
            phase("公開直後の旧側への所有照会")
            assert await service_rpc.request(old, "owns", _OWNED)
            phase("公開直後の新側への所有照会")
            assert not await service_rpc.request(new, "owns", _OWNED)
            # pyfltr: allow-comment missingでは実CLIの宛先解決を索引消失後に、他の事例では公開直後に確かめる。
            if registration == "missing":
                await shared_operations(new)
            else:
                await show_running(new)
                phase("新側受付時の追送CLI")
                await steer_cli()
            expected = 3 if legacy else 2
            assert (tmp_path / "delivered-steer").read_text(encoding="utf-8").splitlines() == ["steered"] * expected

            if registration is not None:
                if earlier_children:
                    assert earlier_children[0].poll() is None and "earlier" in registry.generations()
                with agents_generation_index.locked_index(directory) as data:
                    if registration == "replaced":
                        data["generations"]["old"].update(process="ended-duplicate", ready=False, retired=True)
                    else:
                        data["generations"].pop("old")
                    (directory / "old.json").unlink()
                assert await service_rpc.request(old, "owns", _OWNED)
                assert not await service_rpc.request(new, "owns", _OWNED)
                if registration == "missing":
                    phase("旧世代の索引消失後の追送CLI")
                    await steer_cli()
                    assert (tmp_path / "delivered-steer").read_text(encoding="utf-8").splitlines() == ["steered"] * (
                        expected + 1
                    )

            (tmp_path / "finish-turn").touch()
            phase("旧サービスのプロセス終了")
            assert await asyncio.to_thread(processes[0].wait, 20) == 0
            processes.pop()
            phase("移管後の所有照会")
            assert await service_rpc.request(new, "owns", _OWNED)
            owner = session_registry.resolve(_SESSION, state_root=directory.parent.parent)
            assert owner.server_instance == new["server_instance"]
            if registration == "replaced":
                assert registry.generations()["old"]["process"] == "ended-duplicate"
            elif registration == "missing":
                assert "old" not in registry.generations()
                assert earlier_children[0].poll() is None
            else:
                assert registry.retired("old", old["process"])
            phase("終了結果の回収CLI")
            stdout, stderr = await asyncio.to_thread(
                subprocess_diagnostics.communicate_with_timeout_diagnostics,
                wait_cli,
                "\n",
                timeout=12,
                diagnose=lambda: subprocess_diagnostics.agents_state_snapshot(
                    tmp_path / "state", parent=_PARENT, session_id=_SESSION, processes=processes
                ),
            )
            assert wait_cli.returncode == 0 and "旧世代の作業結果" in stdout, (stdout, stderr)
            if registration == "missing":
                journal = wait_journal.journal_path(_PARENT, directory.parent.parent)
                assert [
                    entry["row"]["turn_seq"]
                    for entry in wait_journal.read(journal).entries
                    if entry["row"].get("session_id") == _SESSION and entry["row"].get("status") == "completed"
                ] == [1]
    finally:
        phase("新サービスと残存子の片付け")
        if wait_cli is not None:
            with wait_cli:
                wait_cli.kill()
        earlier_connection.close()
        stop.set()
        if serving is not None:
            await asyncio.gather(serving, return_exceptions=True)
        for process in (*processes, *earlier_children):
            process.kill()
            process.wait()
        phase("完了")
