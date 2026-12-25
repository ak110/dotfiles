from __future__ import annotations

import dataclasses

from agent_toolkit._agents_server import manager, turn_state
from agent_toolkit._agents_server.session_state import SessionState


async def check_wait(owner: manager.AgentsServerManager, session: SessionState) -> None:
    assert isinstance(session.hold, turn_state.UsageLimitWait)
    session.hold_result(dataclasses.replace(session.hold, check_at=0.0))
    await owner._advance_child_session_wait(session)
    _, check = owner._recovery_checks[session.session_id]
    await check
    await owner._advance_child_session_wait(session)
