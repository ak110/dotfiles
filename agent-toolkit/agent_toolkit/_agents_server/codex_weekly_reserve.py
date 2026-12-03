from __future__ import annotations

import logging

from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._atk import codex_connection, config_resolution, usage_refresh
from agent_toolkit._common import codex_models, codex_reserve, connection_limit
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")

NEXT_ACTION = (
    "Codexの委譲は週次枠のリセット後に再開する。急ぎの作業はClaudeなど別エンジンの候補で起動する。"
    "ユーザーのChatGPT・Codexの利用には影響しない。"
)


async def refresh() -> None:
    try:
        await codex_models.with_app_server(usage_refresh.read_codex_usage)
    except (OSError, RuntimeError, ValueError) as error:
        _LOG.warning("Codexの週次の使用率を取得し直せないため、直近の観測で判定する: %s", error)


async def current() -> codex_reserve.Reserve | None:
    reserve = await run_file_operation(codex_reserve.observed)
    if codex_reserve.stale(reserve):
        await refresh()
        reserve = await run_file_operation(codex_reserve.observed)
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
