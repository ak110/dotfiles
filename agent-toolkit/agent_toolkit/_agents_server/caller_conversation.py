from __future__ import annotations

import json
from collections.abc import Mapping

from agent_toolkit._agents_server import launcher_records, manager_types, shared_layout, shared_roots, state
from agent_toolkit._agents_server.file_operations import run_file_operation
lazy from agent_toolkit._agents_server import manager


class CallerConversation:
    def __init__(self, identity: shared_roots.StatusFileIdentity, environment: Mapping[str, str]) -> None:
        self._identity = identity
        self._codex_thread_id = environment.get("CODEX_THREAD_ID")

    @property
    def root_session_id(self) -> str:
        return self._identity.root_session_id

    @property
    def file_name(self) -> str:
        return self._identity.file_name

    def launcher_session_id(self) -> str | None:
        if (host := self._host_session_id()) is not None:
            return host
        if not self.root_session_id.startswith(shared_roots.PROCESS_ROOT_PREFIX):
            return self.root_session_id
        thread_id = self._codex_thread_id
        return thread_id if thread_id and shared_layout.valid_session_id(thread_id) else None

    def launcher_is_codex(self, session_id: str) -> bool:
        return session_id == self._codex_thread_id

    def launcher_record_context(self) -> manager_types.LauncherRecord:
        return launcher_records.launcher_record(self.launcher_session_id())

    async def has_weekly_limit_for_all(self, phase: str, launch_kind: state.LaunchKind, launch: manager_types.Launch) -> bool:
        launcher = await run_file_operation(self.launcher_session_id)
        async with manager.AgentsServerManager(launcher=launcher) as reader:
            return await reader.has_weekly_limit_for_all(phase, launch_kind, launch)

    def _host_session_id(self) -> str | None:
        writer_session_id = self._identity.host_session_id
        if writer_session_id is None:
            return None
        path = shared_layout.hosts_directory(self.root_session_id) / f"{writer_session_id}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError, json.JSONDecodeError:
            return writer_session_id
        host_session_id = payload.get("host_session_id") if isinstance(payload, dict) else None
        if (
            isinstance(payload, dict)
            and payload.get("version") == 1
            and isinstance(host_session_id, str)
            and shared_layout.valid_session_id(host_session_id)
        ):
            return host_session_id
        return writer_session_id
