import asyncio
from typing import Any

from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server

from agent_toolkit._agents_server.mcp_tools import mcp


async def _run() -> None:
    server: Server[Any] = Server(
        "agents_server",
        instructions=mcp._agents_instructions,  # pylint: disable=protected-access
        on_list_tools=mcp._list_registered_tools,  # pylint: disable=protected-access
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options(NotificationOptions(tools_changed=True)))


if __name__ == "__main__":
    asyncio.run(_run())
