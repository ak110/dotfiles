from __future__ import annotations

import asyncio
import dataclasses
import logging
import pathlib

from agent_toolkit._agents_server import codex_spawn_diagnostics
from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._atk import codex_connection, config_resolution, usage_refresh
from agent_toolkit._atk.usage_limit_policy import should_wait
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

LIMIT_NEXT_ACTION = (
    "Codexの委譲は利用枠のリセット後に再開する。リセット予定より早く回復することもあるため、起動のたびに観測を読み直す。"
    "急ぎの作業はClaudeなど別エンジンの候補で起動する。"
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


def _recoverable(limit: codex_reserve.Limit) -> bool:
    """`codex_auto_reset`のリセット権で回復しうるかを返す。在庫が未観測なら回復しうるとする。  pyfltr: allow-comment"""
    if not limit.weekly_only or not config_resolution.codex_auto_reset_enabled():
        return False
    count = usage_settings.read_metadata("codex").get("reset_available_count")
    return not isinstance(count, (int, float)) or isinstance(count, bool) or count > 0


def blocking_limit() -> codex_reserve.Limit | None:
    """手元の観測だけで、起動を止める上限到達を返す。観測は取り直さない。  pyfltr: allow-comment

    起動前の検査（`reached_limit`）と、従量課金へ移る前に他の候補を数える判定（`configured_model`）が同じ条件を使う。
    """
    limit = codex_reserve.limit_reached()
    if limit is None or codex_reserve.stale(limit) or should_wait("codex", limit.limit_type) or _recoverable(limit):
        return None
    return limit


async def reached_limit() -> codex_reserve.Limit | None:
    """観測が新しく上限に達し、リセット権でも回復できず、解除を待たない時の上限到達を返す。  pyfltr: allow-comment

    取り置き（`codex_reserve_margin`）の有効・無効によらない。
    `codex_usage_limit_wait`が解除を待つ種類の上限は返さない（従来どおり起動して解除を待ち、自動で再開する）。上限到達の観測が古ければ取り直し、
    取り直しても古いか、取り直した観測が上限未満なら起動を試す（リセット予定より早い不定期のリセットを起動の前に反映するため）。
    上限未満の古い観測は取り直さない（起動の失敗が観測を更新し、次の起動で判定できるため）。
    """
    limit = await run_file_operation(codex_reserve.limit_reached)
    if limit is not None and codex_reserve.stale(limit):
        await _refresh_once()
    return await run_file_operation(blocking_limit)


def subscription_first(role: str) -> bool:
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
    elif not await run_file_operation(subscription_first, codex_connection.role_of(model_type)):
        return
    reserve = await current()
    if reserve is not None and reserve.reached:
        raise StartCandidateUnavailable(reserve.describe(), next_action=NEXT_ACTION, scope="launch_engine")
    limit = await reached_limit()
    if limit is not None:
        raise StartCandidateUnavailable(limit.describe(), next_action=LIMIT_NEXT_ACTION, scope="launch_engine")


async def check_reply(*, subscription: bool) -> None:
    if not subscription:
        return
    reserve = await current()
    if reserve is not None and reserve.reached:
        raise ActionableError(
            reserve.describe() + "。新しいturnを開始していない（実行中のturnは止めない）",
            next_action=NEXT_ACTION,
        )
