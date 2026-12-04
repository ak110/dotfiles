import logging
import os
from collections.abc import Callable
from typing import Literal

from agent_toolkit._agents_server import service_transport

ENV = "AGENT_TOOLKIT_TRACE_CODEX_QUERY_SPAWNS"
_LOG = logging.getLogger("agent-toolkit.agents-server.codex")
type Query = Literal["weekly_usage", "limit_model_catalog", "role_model_catalog"]


def observe(query: Query) -> Callable[[int], None] | None:
    if os.environ.get(ENV) != "1":
        return None

    def record(pid: int) -> None:
        try:
            identity = service_transport.process_identity(pid)
        except OSError, ValueError, IndexError:
            _LOG.info("codex_query_spawn operation=%s child=unavailable pid=%d", query, pid)
        else:
            _LOG.info("codex_query_spawn operation=%s child=%s", query, identity)

    return record
