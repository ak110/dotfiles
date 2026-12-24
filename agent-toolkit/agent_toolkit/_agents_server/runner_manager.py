"""担当1人のプロセスが持つmanager。渡す本文への印と案内を足し、子の終わりを担当のDBから読む。  pyfltr: allow-comment"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, override

from agent_toolkit._agents_server import (
    backends,
    manager_types,
    result_contract,
    unstarted_switch,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.resume_waits import has_pending_auto_resume_targets
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._agents_server.state_resume import SessionResumeState
from agent_toolkit._common import (
    agents_db,
    message_format,
)

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")
_ABSENT_VALUES = (
    "起動した側が渡した次の環境変数は、この担当のプロセスに届いていない: {names}\n"
    "その値が要る操作は実行せず、値を持つ会話からの追送が要ることを、変数名と一緒に結果へ書いて返す。ほかの作業は続ける。"
)


class RunnerManager(AgentsServerManager):
    """1人の担当だけを持つmanager。登録簿と状態ファイルへは書かない。  pyfltr: allow-comment"""

    def __init__(self, agent: sqlite3.Row, connection: sqlite3.Connection, environment: Mapping[str, str]) -> None:
        super().__init__(status_writer=None, launcher_environment=environment)
        self._agent_id = agent["id"]
        self._owner_root = agent["owner_root"]
        self._launcher = agent["launcher"]
        self._connection = connection
        self.request_id: int | None = None
        """エンジンへ渡している依頼の番号。渡す本文の末尾にだけ印を付ける。  pyfltr: allow-comment"""
        self.on_started: Callable[[SessionState], None] | None = None
        self.absent: tuple[str, ...] = ()
        """起動した側が渡し、この実行に届いていない環境変数の名前。

        この実行が渡す本文には毎回添える。1回で済ませると、届かなかった追送や候補を替えた始め直しの後に、
        作業する担当へ伝わらない。  pyfltr: allow-comment
        """
        self._absent_logged = False
        self.opening = False
        """新しい会話を始めている途中か。  pyfltr: allow-comment"""
        self.unread: Callable[[SessionState], Awaitable[tuple[str, ...] | None]] | None = None

    @override
    async def _unread_followups(self, session: SessionState) -> tuple[str, ...]:
        unread = None if self.unread is None else await self.unread(session)
        return await super()._unread_followups(session) if unread is None else unread

    def _with_absent(self, prompt: str) -> str:
        """会話を動かす時にだけ、記録と担当への案内をする。中断と破棄は値を使わない。  pyfltr: allow-comment"""
        if not self.absent:
            return prompt
        if not self._absent_logged:
            self._absent_logged = True
            _LOG.warning("withheld_environment_absent agent=%s names=%s", self._agent_id, ",".join(self.absent))
        return f"{prompt}\n\n{_ABSENT_VALUES.format(names='、'.join(self.absent))}"

    def _marked(self, prompt: str) -> str:
        return prompt if self.request_id is None else f"{prompt}\n{message_format.request_marker(self.request_id)}"

    @override
    async def _start_until_initialized(self, engine: str, prompt: str, *args: Any, **kwargs: Any) -> SessionState:
        return await super()._start_until_initialized(engine, self._marked(self._with_absent(prompt)), *args, **kwargs)

    @override
    async def _deliver_message(self, session_id: str, prompt: str, **kwargs: Any) -> manager_types.Delivered:
        return await super()._deliver_message(session_id, self._marked(self._with_absent(prompt)), **kwargs)

    @override
    async def _save_started_session(self, session: SessionState) -> list[dict[str, str]]:
        """レーン担当の予約を放す前に、動作中の担当としてDBへ残す。  pyfltr: allow-comment"""
        warnings = await super()._save_started_session(session)
        if self.on_started is not None:
            self.on_started(session)
        return warnings

    @override
    def _worker_ids(self, replaces: str | None) -> tuple[str, ...]:
        return (self._agent_id,)

    @override
    def _seat(self) -> str:
        return self._agent_id

    @override
    async def _claim_resume(self, resume_state: SessionResumeState) -> bool:
        return True

    @override
    def launcher_session_id(self) -> str | None:
        return self._launcher

    @override
    def _backend(self, engine: str) -> backends.Backend:
        backend = self._backends.get(engine)
        if backend is None:
            backend = backends.create_backend(
                engine,
                self.sessions,
                self._condition,
                expire_session=self._expire_session,
                root_session_id=self._owner_root,
                log_directory=agents_db.event_log_directory(),
                validate_session_id=self._validate_session_id,
            )
            vars(backend)["_publish_registry"] = False
            self._backends[engine] = backend
        return backend

    @override
    async def _advance_pending_result(self, session: SessionState) -> None:
        """新しい側の子の終わりをDBから取り込み、続きは今までの再開の処理に任せる。  pyfltr: allow-comment"""
        if session.claude_api_resume_pending and (self.opening or unstarted_switch.applies(session)):
            # 作業を始める前に接続が失敗した会話は続けず、runnerが次の接続の新しい会話で始め直す。  # pyfltr: allow-comment
            return
        collected = False
        for child in [key for key in session.live_child_session_ids if agents_db.is_agent_id(key)]:
            row = agents_db.agent(self._connection, child)
            if row is not None and (row["state"] in agents_db.OPEN_STATES or agents_db.open_requests(self._connection, child)):
                continue
            session.live_child_session_ids.discard(child)
            if agents_db.pending_reports(self._connection, [child]):
                session.record_child_completion(child)
            else:
                session.discard_child_completions((child,))
                collected = True
        pending = session.pending_result
        if (
            collected
            and pending is not None
            and not has_pending_auto_resume_targets(session)
            and not session.terminal_child_session_ids
            and not result_contract.is_session_wait_statement(session, pending.get("agent_message"))
        ):
            self._publish_pending_result(session)
            return
        await super()._advance_pending_result(session)
