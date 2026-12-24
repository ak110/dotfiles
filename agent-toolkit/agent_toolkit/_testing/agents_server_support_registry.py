from __future__ import annotations

import asyncio
import contextlib
import json
import pathlib
import subprocess
import sys
from collections.abc import AsyncGenerator
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import shared_roots, state
from agent_toolkit._common import session_registry, session_registry_state, state_paths

# テストでは共有状態とバックエンドの内部境界も直接検証する。
from agent_toolkit._testing import legacy_registry, legacy_status_files, manager_conversation
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend, install_backend


@contextlib.asynccontextmanager
async def _resume_test_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> AsyncGenerator[tuple[server_manager.AgentsServerManager, legacy_status_files.StatusFile]]:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    writer = legacy_status_files.StatusFile(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    async with legacy_status_files.serving(writer) as manager:
        backend = FakeBackend(manager.sessions, "claude")
        _install_backend(manager, "claude", backend)
        writer.flush()
        yield manager, writer


def _expire_launched_session(manager: server_manager.AgentsServerManager, session: state.SessionState) -> None:
    """保持期限を過ぎた終了sessionとして、同じmanagerの`send_message`で再開させる。"""
    session.retention_deadline = asyncio.get_running_loop().time() - 1
    manager.sessions[session.session_id] = session


def _restart_with_registry_record(manager: server_manager.AgentsServerManager, session: state.SessionState) -> None:
    legacy_registry.publish_session(session)
    manager_conversation.adopt(manager, session.session_id)


def _publish_recovered_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    session_id: str,
    status: str,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.from_status(cast(Any, status), result_available=True),
        engine="codex",
        cwd=str(tmp_path),
        model="model",
        effort="high",
        model_type="execute",
        turn_seq=2,
    )


@contextlib.asynccontextmanager
async def _writer_backed_manager(
    tmp_path: pathlib.Path,
) -> AsyncGenerator[tuple[server_manager.AgentsServerManager, legacy_status_files.StatusFile]]:
    writer = legacy_status_files.StatusFile(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    async with legacy_status_files.serving(writer) as manager:
        install_backend(manager, "codex", FakeBackend(manager.sessions, "codex"))
        writer.flush()
        yield manager, writer


def exited_process_identity() -> session_registry.ProcessIdentity:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
        identity = session_registry.ProcessIdentity.of(process.pid)
        process.wait()
    assert identity is not None
    return identity


def strip_released_resume_info(session_id: str, state_root: pathlib.Path | None = None) -> None:
    path = session_registry.registry_directory(state_root) / f"{session_id}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    for key in (*session_registry_state.RELEASED_RESUME_KEYS.values(), "resume_info"):
        payload.pop(key, None)
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
