from typing import Any

from agent_toolkit._agents_server import state
from agent_toolkit._testing.agents_server_support import FakeBackend


class StartedBackend(FakeBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        session.observe_model_output()
        return session
