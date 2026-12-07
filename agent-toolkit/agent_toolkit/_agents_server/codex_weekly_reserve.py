from __future__ import annotations

import asyncio
import dataclasses
import logging
import pathlib

from agent_toolkit._agents_server import codex_spawn_diagnostics
from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._atk import codex_connection, config_resolution, usage_refresh
from agent_toolkit._common import codex_models, codex_reserve, connection_limit, state_paths, usage_settings
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")


@dataclasses.dataclass
class _Refresh:
    task: asyncio.Task[None]
    waiters: int = 0


_pending: dict[tuple[asyncio.AbstractEventLoop, pathlib.Path, str], _Refresh] = {}

NEXT_ACTION = (
    "Codexの委譲は週次枠のリセット後に再開する。急ぎの作業はClaudeなど別エンジンの候補で起動する。"
    "ユーザーのChatGPT・Codexの利用には影響しない。"
)


async def refresh() -> None:
    if usage_refresh.refresh_disabled():
        return
    try:
        await codex_models.with_app_server(
            usage_refresh.read_codex_usage, on_spawn=codex_spawn_diagnostics.observe("weekly_usage")
        )
    except (OSError, RuntimeError, ValueError) as error:
        _LOG.warning("Codexの週次の使用率を取得し直せないため、直近の観測で判定する: %s", error)


async def _refresh_once() -> None:
    try:
        key = (asyncio.get_running_loop(), state_paths.state_dir(), usage_settings.context_id())
    except ValueError:
        await refresh()
        return
    pending = _pending.get(key)
    if pending is None or pending.task.done():
        pending = _Refresh(asyncio.create_task(refresh()))
        _pending[key] = pending
    pending.waiters += 1
    try:
        await asyncio.shield(pending.task)
    finally:
        pending.waiters -= 1
        if not pending.waiters:
            if _pending.get(key) is pending:
                del _pending[key]
            if not pending.task.done():
                pending.task.cancel()
                await finish_task(asyncio.gather(pending.task, return_exceptions=True))


def _observed() -> tuple[bool, codex_reserve.Reserve | None]:
    margin = config_resolution.codex_reserve_margin()
    if margin is None:
        return False, None
    return True, codex_reserve.observed(margin_percent=margin)


async def current() -> codex_reserve.Reserve | None:
    enabled, reserve = await run_file_operation(_observed)
    if enabled and codex_reserve.stale(reserve):
        await _refresh_once()
        _, reserve = await run_file_operation(_observed)
    return reserve


def _subscription_first(role: str) -> bool:
    if not codex_connection.managed():
        return True
    order = config_resolution.connection_order("codex", role)
    return bool(order) and order[0] == "subscription"


async def check_start(model_type: str | None) -> None:
    if config_resolution.PAYG_MODE.get() == "only":
        return
    limit = connection_limit.current()
    if limit is not None:
        if limit != ("codex", "subscription"):
            return
    elif not await run_file_operation(_subscription_first, codex_connection.role_of(model_type)):
        return
    reserve = await current()
    if reserve is not None and reserve.reached:
        raise StartCandidateUnavailable(reserve.describe(), next_action=NEXT_ACTION, scope="launch_engine")


async def check_reply(*, subscription: bool) -> None:
    if not subscription:
        return
    reserve = await current()
    if reserve is not None and reserve.reached:
        raise ActionableError(
            reserve.describe() + "。新しいturnを開始していない（実行中のturnは止めない）",
            next_action=NEXT_ACTION,
        )
