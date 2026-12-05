import asyncio
import os
import pathlib

import pytest

from agent_toolkit._agents_server import service, service_transport
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import runtime_environment

pytestmark = pytest.mark.timeout(20)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_main_loop_survives_transient_registry_read_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受付世代の一時的な読み取りの失敗では管理サービスを止めず、次の周回で確かめ直す。  pyfltr: allow-comment

    2026-12-05、試験の故障注入が主ループの退役判定へ漏れ、`OSError`で管理サービスごと終了した。
    共有ファイルの一時的な読み取りの失敗は実運用でも起きうる。
    """
    caller = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    directory = service_transport.namespace(caller)
    GenerationRegistry(directory).reserve("old", tmp_path / "old", "1.0.0")
    current = ServiceCoordinator._current
    failures: list[str] = []

    def flaky(self: ServiceCoordinator) -> dict:
        if len(failures) < 3:
            failures.append(self.generation)
            raise OSError("受付世代を一時的に読めない")
        return current(self)

    monkeypatch.setattr(ServiceCoordinator, "_current", flaky)
    stop = asyncio.Event()
    serving = asyncio.create_task(service.run(directory, "old", stop=stop))
    try:
        async with asyncio.timeout(10):
            while len(failures) < 3 and not serving.done():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.6)
        assert not serving.done()
    finally:
        stop.set()
        async with asyncio.timeout(10):
            await serving
