from __future__ import annotations

import logging
import os
import pathlib
import sys
import uuid
from typing import Any

import anyio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolRequestParams, CallToolResult, InputRequiredResult, TextContent

from agent_toolkit._agents_server import direct, host_observation, logging_config, mcp_tools, mcp_transport
from agent_toolkit._common import delegated_session, inherited_venv, runtime_environment
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


class Tools:
    def __init__(self, caller: runtime_environment.CallerContext) -> None:
        self._conversations = direct.Conversations(caller)

    async def call(self, _context: Any, params: CallToolRequestParams) -> CallToolResult | InputRequiredResult:
        try:
            if (removed := mcp_tools.removed_tool(params.name)) is not None:
                raise removed
            async with self._conversations.bound(params.meta):
                return await mcp_tools.mcp._call_registered_tool(None, params)
        except ActionableError as error:
            return CallToolResult(content=[TextContent(type="text", text=error.message)], is_error=True)

    async def close(self) -> None:
        await self._conversations.close()


async def _serve(caller: runtime_environment.CallerContext) -> None:
    tools = Tools(caller)
    delegated = delegated_session.is_delegated(caller.environment)
    server: Server[Any] = Server(
        "agents_server",
        instructions=mcp_tools.instructions_for(delegated=delegated),
        on_list_tools=lambda context, _params: mcp_tools.list_tools_for(context.session.client_params, delegated=delegated),
        on_call_tool=tools.call,
    )
    tracker = mcp_transport._InitializationLogTracker(caller.connection_id)
    try:
        async with stdio_server() as (read, write):
            await server.run(
                mcp_transport._InitializationLoggingReceiveStream(read, tracker),
                mcp_transport._InitializationLoggingSendStream(write, tracker),
                server.create_initialization_options(),
            )
    finally:
        tracker.transport_closed()
        await tools.close()


def main() -> int:
    launch = {name: os.environ.pop(name) for name in (logging_config.LAUNCH_RECORD_ENV,) if name in os.environ}
    inherited_venv.strip_inherited_venv(os.environ)
    host, settings = host_observation.observe_host(os.getpid())
    caller = runtime_environment.CallerContext(
        {**os.environ, delegated_session.CALLER_PLUGIN_ROOT_ENV: str(pathlib.Path(__file__).resolve().parents[2])},
        pathlib.Path.cwd(),
        connection_id="mcp-" + uuid.uuid4().hex,
        parent_settings=settings,
        host_process=None if host is None else dict(host),
    )
    logging_config.configure_logging()
    logging_config.start_server_instance(environment=launch)
    try:
        anyio.run(_serve, caller)
    except BaseException as error:
        _LOG.exception("MCPのツールのプロセスが異常終了しました")
        logging_config.record_instance_event("exited", outcome="exception", exception_type=type(error).__name__)
        raise
    else:
        logging_config.record_instance_event("exited", outcome="normal")
    finally:
        logging_config.end_server_instance()
        logging_config.close_logging()
    return 0


if __name__ == "__main__":
    sys.exit(main())
