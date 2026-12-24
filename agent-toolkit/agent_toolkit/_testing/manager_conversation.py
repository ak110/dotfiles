"""ツールの関数を、runnerを通さずに試験のプロセスの担当の管理へつなぐ。  pyfltr: allow-comment

製品では担当ごとのプロセスが担当の管理を持つため、模擬エンジンの担当をツールから操作する試験だけが使う。
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
import weakref
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    adoption,
    direct_context,
    mcp_tools,
    responses,
    result_projection,
    runner_client,
    session_listing,
    shared_roots,
    status_rows,
)
from agent_toolkit._agents_server.caller_conversation import CallerConversation
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.manager_types import Started
from agent_toolkit._agents_server.state import SessionResumeState
from agent_toolkit._common import session_registry

WAIT_SECONDS: weakref.WeakKeyDictionary[Any, float] = weakref.WeakKeyDictionary()
"""`wait`が終わりを待つ秒数。指定がなければ1秒とする。  pyfltr: allow-comment"""


async def wait(manager: Any) -> dict[str, Any]:
    """runnerの周回と同じ処理を進め、最初に終わった担当の結果を1回だけ返す。  pyfltr: allow-comment"""
    deadline = time.monotonic() + WAIT_SECONDS.get(manager, 1.0)
    while True:
        await manager._process_auto_resume()
        ended = [session for session in manager.sessions.values() if session.result_available and not session.result_delivered]
        if ended:
            session = min(ended, key=lambda session: session.finalized_at or "")
            session.result_delivered = True
            return {"session_id": session.session_id, **await manager._result_response_async(session)}
        for identifier, resume in manager.expired_sessions.items():
            if (result := manager._stopped_result_response(resume)) is not None:
                manager.expired_sessions[identifier] = dataclasses.replace(resume, result_delivered=True)
                return {"session_id": identifier, **result}
        working = [session for session in manager.sessions.values() if not session.result_available]
        if not working and not manager._pending_resumes:
            return {"status": "expired"}
        if time.monotonic() >= deadline:
            session = working[0] if working else next(iter(manager._pending_resumes.values())).state
            return {"session_id": session.session_id, "status": "running"}
        await asyncio.sleep(0.01)


async def release(manager: Any, session_id: str) -> None:
    """終わった担当の資源を放し、続けるための状態だけを残す。  pyfltr: allow-comment"""
    manager._expire_session(session_id)
    await manager._wait_for_resource_release(session_id)


def adopt(manager: Any, session_id: str) -> SessionResumeState:
    """古い登録簿の記録を、担当の取り込みと同じ変換で、続けられる状態にする。  pyfltr: allow-comment"""
    resolution = session_registry.resolve(session_id)
    info = resolution.resume_info or resolution.handoff_info
    assert info is not None
    manager.expired_sessions[session_id] = adoption._resume_state(session_id, info)
    return manager.expired_sessions[session_id]


def activate(manager: Any) -> None:
    """runnerの周回と同じ処理を、管理を閉じるまで裏で進める。  pyfltr: allow-comment"""

    async def monitor() -> None:
        while manager._close_task is None:
            await manager._process_auto_resume()
            await asyncio.sleep(0.01)

    _MONITORS[manager] = asyncio.create_task(monitor())


_MONITORS: weakref.WeakKeyDictionary[Any, asyncio.Task[None]] = weakref.WeakKeyDictionary()


async def show(manager: Any, session_id: str, *, verbose: bool = False) -> dict[str, Any]:
    """担当の行を、runnerがDBへ書く形から公開する項目へ絞って返す。  pyfltr: allow-comment"""
    pending = manager._pending_resumes.get(session_id)
    session = (
        manager.sessions.get(session_id)
        or (None if pending is None else pending.state)
        or manager.expired_sessions.get(session_id)
    )
    if session is None:
        raise runner_client.unknown(session_id)
    fields = (*runner_client._SHOW_FIELDS, *runner_client._VERBOSE_FIELDS) if verbose else runner_client._SHOW_FIELDS
    available = getattr(session, "result_available", session.finalized_at is not None) and not session.result_delivered
    return runner_client._public({**status_rows._serialize_session(session), "result_available": available}, fields)


_LIST_FIELDS = (
    "session_id",
    "status",
    "label",
    "engine",
    "model",
    "effort",
    "last_action",
    "api_error",
    "result_available",
    "seconds_since_activity",
)


async def listed(manager: Any, *, include_terminated: bool = False) -> dict[str, Any]:
    identifiers = dict.fromkeys(
        [*manager.sessions, *manager._pending_resumes, *manager.expired_sessions, *manager.expired_sessions]
    )
    rows = [await show(manager, identifier, verbose=True) for identifier in identifiers]
    return {
        "sessions": [
            {key: row[key] for key in _LIST_FIELDS if key in row}
            for row in rows
            if include_terminated or row["status"] in {"starting", "running"} or row["result_available"]
        ]
    }


class ManagerConversation:
    def __init__(self, manager: Any) -> None:
        self.manager = manager

    async def adopt(self, session_id: str) -> None:
        del session_id

    async def start(self, mode: str, prompt: str, cwd: str, *, model_type: str | None, **options: Any) -> Started:
        if (accepted := runner_client.ON_ACCEPTED.get(None)) is not None:
            accepted()
        return self._with_root(await self.manager.start(model_type, prompt, cwd, launch_kind=mode, **options))

    def _with_root(self, response: Any) -> Any:
        root = getattr(self.manager, "_root_session_id", None)
        return response if root is None else {**response, "root_session_id": root}

    async def forward(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        given = {key: value for key, value in arguments.items() if value is not None}
        if tool == "start":
            names = {"handoff_record_only": "record_only", "prompt": "instruction"}
            options = {names.get(key, key): value for key, value in given.items() if key != "handoff_from"}
            response = await self.manager.start_handoff(given["handoff_from"], **{"model_type": None, **options})
            return self._with_root(
                {
                    **responses.public_start_response(response),
                    "cwd": response["cwd"],
                    "model_type": response["model_type"],
                }
            )
        assert tool == "send_message"
        given.pop("previous_result_body", None)
        session_id, prompt, timeout = given.pop("session_id"), given.pop("prompt", None), given.pop("timeout")
        response = await self.manager.send_message(session_id, prompt, timeout, **given)
        public = responses.public_send_message_response(response)
        if previous := response.get("previous_result"):
            # 製品のrunnerは、前のturnの結果を応答に載せず、結果として残す。  # pyfltr: allow-comment
            public["previous_result"] = result_projection.public_result(previous)
        return self._with_root(public)

    async def kill(self, session_id: str, timeout: float, *, stop: bool, force: bool) -> dict[str, Any]:
        del stop
        return await self.manager.kill(session_id, timeout, **({"force": True} if force else {}))

    async def listing(self, include_terminated: bool) -> dict[str, Any]:
        response = await listed(self.manager, include_terminated=include_terminated)
        if (root := self.manager._root_session_id) is not None:
            response["root_session_id"] = root
        session_listing.add_activity_summary(response, session_listing.activity_summary(response["sessions"]))
        return response

    async def show(self, session_id: str, delivery_id: str | None, *, verbose: bool = False) -> dict[str, Any]:
        del delivery_id
        return await show(self.manager, session_id, verbose=verbose)


def caller_of(manager: Any) -> Any:
    """担当の管理の起動元に当たる会話を返す。会話の代役を渡した時は、それを返す。  pyfltr: allow-comment"""
    if not isinstance(manager, AgentsServerManager):
        return manager
    launcher = manager.launcher_session_id()
    root = manager._root_session_id or f"{shared_roots.PROCESS_ROOT_PREFIX}test"
    caller = CallerConversation(shared_roots.StatusFileIdentity(root, "root.json", launcher), {})
    # 製品は同じ会話が起動した担当の記録をDBから読む。ここでは試験のプロセスの担当を読む。  # pyfltr: allow-comment
    caller.has_weekly_limit_for_all = manager.has_weekly_limit_for_all
    return caller


def use(monkeypatch: pytest.MonkeyPatch, manager: Any) -> None:
    """この後のツールの呼び出しを、渡した担当の管理へつなぐ。  pyfltr: allow-comment"""
    caller = caller_of(manager)
    monkeypatch.setattr(mcp_tools, "_caller", lambda: mcp_tools.CALLER.get() or caller)
    monkeypatch.setattr(direct_context, "current", lambda: direct_context.CURRENT.get(None) or ManagerConversation(manager))
