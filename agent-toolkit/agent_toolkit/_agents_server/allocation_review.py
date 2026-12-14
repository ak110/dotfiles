from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import plugin_root, service_transport, turn_state
from agent_toolkit._agents_server.service_start_requests import StartRequests
from agent_toolkit._common import delegated_session, runtime_environment
lazy from agent_toolkit._atk import usage_control

_ROLE = "allocation-review"
_LOG = logging.getLogger(__name__)
_REJECTION_LIMIT = 2000
type Dispatch = Callable[[Any, CallToolRequestParams], Awaitable[Any]]


def on_start(starts: StartRequests, dispatch: Dispatch) -> Callable[[str | None], None]:
    def schedule(role: str | None) -> None:
        if role and Path(role).name.removesuffix(".subagent.md") == _ROLE:
            return
        task = asyncio.create_task(_review(starts.process, dispatch))
        starts.tasks.add(task)
        task.add_done_callback(starts.tasks.discard)

    return schedule


def _begin(process: str) -> bool:
    store = usage_control.local_store()
    snapshot = store.snapshot()
    if not usage_control.review_due():
        return False
    return store.begin_review(usage_control.review_inputs(snapshot), process, service_transport.process_alive, snapshot)


def _finish(process: str, reason: str) -> None:
    store = usage_control.local_store()
    store.finish_review(process, usage_control.review_inputs(store.snapshot()), reason)


async def _review(process: str, dispatch: Dispatch) -> None:
    try:
        if not await asyncio.to_thread(_begin, process):
            return
        reason = "見直し中に管理サービスが停止"
        try:
            reason = await _run(dispatch)
        except Exception as error:  # noqa: BLE001 -- 元の委譲の成否から切り離し、機密を含み得る例外の本文は保存しない
            reason = f"見直しの起動または終了確認に失敗（{type(error).__name__}）"
        finally:
            await asyncio.to_thread(_finish, process, reason)
    except Exception:  # noqa: BLE001 -- 配分の記録障害を委譲の処理に伝播させない
        _LOG.exception("期間配分の見直しの状態を記録できません")


async def _run(dispatch: Dispatch) -> str:
    caller = runtime_environment.current()
    assert caller is not None
    # pyfltr: allow-comment 元の会話の完了通知・自動再開・停止対象に見直しを混ぜない。
    environment = dict(caller.environment)
    for key in (
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "AGENT_TOOLKIT_STATUS_HOST_SESSION",
        delegated_session.OWNER_SESSION_ENV,
        delegated_session.DELEGATED_SESSION_ENV,
        delegated_session.LAUNCH_KIND_ENV,
        delegated_session.HANDOFF_PATH_ENV,
    ):
        environment.pop(key, None)
    environment["CODEX_THREAD_ID"] = str(uuid.uuid4())
    document = plugin_root.SERVER_PLUGIN_ROOT / "skills/delegate/roles/allocation-review.subagent.md"
    request = CallToolRequestParams(
        name="start",
        arguments={
            "cwd": str(caller.cwd),
            "subagent_md_path": _ROLE,
            "whole_contract_path": str(document),
        },
    )
    with runtime_environment.bind(dataclasses.replace(caller, environment=environment, connection_id=None, host_process=None)):
        while True:
            result = await dispatch(None, request)
            if not isinstance(result, CallToolResult) or result.is_error:
                return f"見直しの{request.name}要求が拒否された{_rejection(result)}"
            details = result.structured_content or {}
            if details.get("status") in turn_state.TERMINAL_STATUSES:
                return f"判断を保存せずに終了（{details['status']}）"
            request = CallToolRequestParams(name="show", arguments={"session_id": details["session_id"]})
            await asyncio.sleep(5)


def _rejection(result: Any) -> str:
    """拒否の診断本文（除外した候補とその理由）を失敗の理由へ添える。  pyfltr: allow-comment"""
    if not isinstance(result, CallToolResult):
        return ""
    text = " ".join(" ".join(item.text.split()) for item in result.content if isinstance(item, TextContent)).strip()
    return f": {text[:_REJECTION_LIMIT]}" if text else ""
