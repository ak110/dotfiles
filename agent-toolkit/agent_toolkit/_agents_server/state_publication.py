from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import TYPE_CHECKING

from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.logging_config import redact_diagnostic_values
from agent_toolkit._agents_server.state_resume import local_now
from agent_toolkit._common.process_identity import ProcessIdentity
lazy from agent_toolkit._agents_server import state

if TYPE_CHECKING:
    from agent_toolkit._agents_server.state import SessionState


def add_lifecycle_listener(listener: Callable[[SessionState, state.LifecycleEvent], None]) -> None:
    state._LIFECYCLE_LISTENERS.add(listener)


def remove_lifecycle_listener(listener: Callable[[SessionState, state.LifecycleEvent], None]) -> None:
    state._LIFECYCLE_LISTENERS.discard(listener)


def add_touch_listener(
    listener: Callable[[], None],
    *,
    sessions: dict[str, SessionState] | None = None,
    on_session: Callable[[str], None] | None = None,
) -> None:
    state._TOUCH_LISTENERS.add(listener)
    if sessions is not None:
        state._TOUCH_OWNERS[listener] = sessions, on_session


def remove_touch_listener(listener: Callable[[], None]) -> None:
    state._TOUCH_LISTENERS.discard(listener)
    state._TOUCH_OWNERS.pop(listener, None)


def add_terminal_listener(listener: Callable[[SessionState], None]) -> None:
    state._TERMINAL_LISTENERS.add(listener)


def notify_touch_listeners(session: SessionState | None = None) -> None:
    for listener in tuple(state._TOUCH_LISTENERS):
        owner = state._TOUCH_OWNERS.get(listener)
        if session is None or owner is None:
            listener()
        elif owner[0].get(session.session_id) is session:
            if owner[1] is None:
                listener()
            else:
                owner[1](session.session_id)


def remove_terminal_listener(listener: Callable[[SessionState], None]) -> None:
    state._TERMINAL_LISTENERS.discard(listener)


def attach_executor(self: SessionState, pid: int | None) -> None:
    if pid is None or (self.executor_process is not None and self.executor_process.pid == pid):
        return
    self.executor_process = ProcessIdentity.of(pid)


async def attach_executor_async(self: SessionState, pid: int | None) -> None:
    if pid is None or (self.executor_process is not None and self.executor_process.pid == pid):
        return
    self.executor_process = await run_file_operation(ProcessIdentity.of, pid)


def touch(self: SessionState) -> None:
    self.updated_at = local_now()
    message = (
        self.agent_message
        if self.result_available
        else (self.pending_result.get("agent_message") if self.pending_result is not None else None)
    )
    if isinstance(message, str):
        responses = dict(self.final_responses)
        responses[self.turn_seq] = message
        self.final_responses = tuple(responses.items())
    if self.result_available:
        self.terminal_error = (
            json.dumps(redact_diagnostic_values(self.error), ensure_ascii=False) if self.error is not None else None
        )
        if self.finalized_at is None:
            self.finalized_at = local_now()
        if self.retention_deadline is None:
            self.retention_deadline = asyncio.get_running_loop().time() + state.RESULT_RETENTION_SECONDS
    else:
        self.retention_deadline = None
    ended = self.result_available
    event: state.LifecycleEvent | None = None
    if self.status == "running" and not self._lifecycle_running:
        self._lifecycle_running = True
        event = "start"
    elif ended and self._lifecycle_running:
        self._lifecycle_running = False
        event = "terminal"
    if event is not None:
        for lifecycle_listener in tuple(state._LIFECYCLE_LISTENERS):
            lifecycle_listener(self, event)
    if not ended:
        self._terminal_notified = False
    elif not self._terminal_notified:
        self._terminal_notified = True
        state._LOG.info(
            "session_transition event=terminal session_id=%s writer=state status=%s turn_seq=%d",
            self.session_id,
            self.status,
            self.turn_seq,
        )
        for terminal_listener in tuple(state._TERMINAL_LISTENERS):
            terminal_listener(self)
    notify_touch_listeners(self)
