"""更新の前の版の管理サービスが書いた、状態ファイルと終了時の結果を作る。  pyfltr: allow-comment

製品はこれらのファイルを書かない。読む側と取り込みの試験だけが、古い版と同じ形の記録を使う。
"""

from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
from collections.abc import AsyncGenerator, Mapping

from agent_toolkit._agents_server import retained_results, shared_layout, status_rows
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.shared_roots import StatusFileIdentity
from agent_toolkit._agents_server.state import SessionResumeState, SessionState
from agent_toolkit._agents_server.state_publication import add_touch_listener, remove_touch_listener
from agent_toolkit._agents_server.state_resume import terminal_result_payload
from agent_toolkit._common import session_registry
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.session_registry_records import ReleaseReason
from agent_toolkit._testing import legacy_registry


def publish_result(path: pathlib.Path, payload: Mapping[str, object]) -> None:
    """未回収の結果を置く。先の結果が残っていれば、終了の種別を付けた別の名前で置く。  pyfltr: allow-comment"""
    end = retained_results.result_end(payload)
    assert end is not None
    if not any(retained_results.result_end(existing) == end for _, existing in retained_results._entries(path)):
        destination = path.with_suffix(f".{retained_results._suffix(end)}.json") if path.exists() else path
        destination.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(destination, json.dumps(payload, ensure_ascii=False) + "\n")
    retained_results.mark_published(path, end)


class StatusFile:
    """1つの起動元に対する状態ファイル。`flush`で、担当の行・終了時の結果・登録を今の状態にそろえる。  pyfltr: allow-comment"""

    def __init__(
        self, sessions: dict[str, SessionState], identity: StatusFileIdentity, *, state_root: pathlib.Path | None = None
    ) -> None:
        self.sessions = sessions
        self.identity = identity
        self.state_root = state_root
        self.manager: AgentsServerManager | None = None
        self.path = shared_layout.status_directory(identity.root_session_id, state_root) / identity.file_name

    def flush(self) -> None:
        shown = []
        for session in self.sessions.values():
            legacy_registry.publish_session(
                session, launcher=self.identity.host_session_id or self.identity.root_session_id, state_root=self.state_root
            )
            if session.result_available and not session.result_delivered:
                self.retain_result(session)
            if session.announced and not session.result_delivered:
                shown.append(status_rows._serialize_session(session))
        now = datetime.datetime.now().astimezone().isoformat()
        writer = session_registry.owner_process()
        payload = {
            "version": 1,
            "host_session_id": self.identity.host_session_id,
            "heartbeat_at": now,
            "updated_at": now,
            "writer_process": None if writer is None else writer.payload(),
            "sessions": shown,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(payload, ensure_ascii=False) + "\n")

    async def release(self, session_id: str, *, reason: ReleaseReason = "stopped") -> None:
        """終わった担当の資源を放し、未回収の結果を残して、登録を手放した形にする。  pyfltr: allow-comment"""
        assert self.manager is not None
        self.flush()
        if (session := self.manager.sessions.get(session_id)) is None:
            return
        await self.manager._backend(session.engine).release_session(session)
        self.manager._cancel_retention_timer(session_id)
        self.manager.sessions.pop(session_id)
        self.manager.expired_sessions[session_id] = SessionResumeState.from_session(session)
        legacy_registry.release(session_id, reason=reason, state_root=self.state_root)
        self.flush()

    def retain_result(self, session: SessionState) -> None:
        directory = shared_layout.results_directory(self.identity.root_session_id, self.state_root)
        publish_result(
            directory / f"{session.session_id}.json",
            {
                **terminal_result_payload(session),
                "owner_status_file": self.identity.file_name,
                "session": status_rows._serialize_retained_session(session),
            },
        )


@contextlib.asynccontextmanager
async def serving(file: StatusFile) -> AsyncGenerator[AgentsServerManager]:
    """担当の状態が変わるたびに`file`へ書く管理サービスを動かす。  pyfltr: allow-comment"""
    root = file.identity.root_session_id
    async with AgentsServerManager(launcher=file.identity.host_session_id or root, root_session_id=root) as manager:
        manager.sessions.update(file.sessions)
        file.sessions, file.manager = manager.sessions, manager
        add_touch_listener(file.flush, sessions=manager.sessions)
        try:
            yield manager
        finally:
            remove_touch_listener(file.flush)
