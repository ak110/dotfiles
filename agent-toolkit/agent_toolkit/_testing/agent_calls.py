from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import agent_operations, direct_context, runner_client
from agent_toolkit._agents_server.operation_results import OperationResult
from agent_toolkit._common import agents_db


class Refused(Exception):
    pass


async def call(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    result: OperationResult = await agent_operations.perform(name, arguments)
    if result.is_error:
        raise Refused(result.text)
    assert result.value is not None
    return result.value


async def show(session_id: str, *, delivery_id: str | None = None, verbose: bool = False) -> dict[str, Any]:
    if not agents_db.is_agent_id(session_id):
        return await direct_context.current().show(session_id, delivery_id, verbose=verbose)  # ty: ignore[missing-attribute]
    row = agents_db.read(session_id)
    return runner_client.shown(session_id, delivery_id) | ({} if row is None or not verbose else row)


async def listing(*, include_terminated: bool = False) -> dict[str, Any]:
    return await direct_context.current().listing(include_terminated)
