# 受理済みのturnが終わらない旧世代からの公開を、実プロセスの旧世代で検証する。  pyfltr: allow-comment
# pylint: disable=protected-access

import asyncio
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit._agents_server import service_rpc
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_publication_test import (
    _OWNED,
    _isolated_directory,
    _launch_previous_generation,
    _start_generation,
    _wait_for_child_file,
)

pytestmark = pytest.mark.windows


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
