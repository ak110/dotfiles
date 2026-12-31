from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import pathlib
import subprocess
import sys
from collections.abc import AsyncGenerator
from typing import Any

import pytest

from agent_toolkit._agents_server import agents_wait, shared_roots
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import process_tree, session_registry, state_paths
from agent_toolkit._testing import legacy_service_requests, legacy_status_files
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, install_backend


@dataclasses.dataclass
class RetainedExecutor:
    session_id: str
    state_root: pathlib.Path
    executor: subprocess.Popen[str]
    release_calls: list[str]
    _manager: server_manager.AgentsServerManager = dataclasses.field(repr=False)

    def wait_result(self) -> int:
        return agents_wait.wait_for_result(
            environment={"CLAUDE_CODE_SESSION_ID": "release-root"},
            state_root=self.state_root,
        )

    async def resume(self, prompt: str) -> dict[str, Any]:
        return await self._manager.send_message(self.session_id, prompt)


@contextlib.asynccontextmanager
async def retained_executor(
    worktree: pathlib.Path,
    environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    keep_executor: bool = False,
) -> AsyncGenerator[RetainedExecutor]:
    root = state_paths.state_dir()
    writer = legacy_status_files.StatusFile(
        {},
        shared_roots.StatusFileIdentity("release-root", "root.json", None),
        state_root=root,
    )
    with process_tree.process_scope(
        [sys.executable, "-c", "import sys;print('ready',flush=True);sys.stdin.read()"],
        cwd=worktree,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=environment,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as executor:
        async with legacy_status_files.serving(writer) as manager:
            backend = FakeBackend(manager.sessions, "claude")
            install_backend(manager, "claude", backend)
            assert executor.stdout is not None and executor.stdout.readline().strip() == "ready"
            session = await backend.start("担当", str(worktree), None, None)
            session.announced = True
            session.executor_process = session_registry.ProcessIdentity.of(executor.pid)
            _complete(session, message="回収後も受領する結果")

            async def release(owned_session: SessionState, **_kwargs: Any) -> None:
                assert executor is not None
                if not keep_executor:
                    await asyncio.to_thread(executor.communicate, input="")
                backend.release_calls.append(owned_session.session_id)

            monkeypatch.setattr(backend, "release_session", release)
            responder = asyncio.create_task(legacy_service_requests.answer_releases(writer, root))
            try:
                yield RetainedExecutor(session.session_id, root, executor, backend.release_calls, manager)
            finally:
                responder.cancel()
                await asyncio.gather(responder, return_exceptions=True)
