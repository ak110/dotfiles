import asyncio
import pathlib

import pytest

from agent_toolkit._common import agents_db
from agent_toolkit._testing.agents_server_support import FakeBackend


@pytest.mark.parametrize("exit_kind", ["success", "exception", "cancel"])
@pytest.mark.asyncio
async def test_fake_backend_context_reclaims_pending_tasks(exit_kind: str) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def background() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    backend = FakeBackend({}, "codex")

    async def run() -> None:
        async with backend as entered:
            assert entered is backend
            backend.pending.append(asyncio.create_task(background()))
            await started.wait()
            if exit_kind == "exception":
                raise RuntimeError("本文失敗")
            if exit_kind == "cancel":
                raise asyncio.CancelledError

    if exit_kind == "success":
        await run()
    else:
        error = RuntimeError if exit_kind == "exception" else asyncio.CancelledError
        with pytest.raises(error):
            await run()
    assert stopped.is_set()
    assert all(task.done() for task in backend.pending)


def test_databases_in_tests_never_wait_for_the_disk(tmp_path: pathlib.Path) -> None:
    with agents_db.connect(tmp_path) as connection:
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 0
        connection.execute("PRAGMA synchronous=NORMAL")
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 0
