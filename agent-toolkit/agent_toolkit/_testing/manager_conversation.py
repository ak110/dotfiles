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
    direct_context,
    mcp_tools,
    responses,
    result_projection,
    runner_client,
    session_listing,
    status_rows,
)
from agent_toolkit._agents_server.manager_types import Started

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
        for retained in (manager.expired_sessions, manager.stopped_sessions):
            for identifier, resume in retained.items():
                if (result := manager._stopped_result_response(resume)) is not None:
                    retained[identifier] = dataclasses.replace(resume, result_delivered=True)
                    return {"session_id": identifier, **result}
        working = [session for session in manager.sessions.values() if not session.result_available]
        if not working and not manager._pending_resumes:
            return {"status": "expired"}
        if time.monotonic() >= deadline:
            session = working[0] if working else next(iter(manager._pending_resumes.values())).state
            return {"session_id": session.session_id, "status": "running"}
        await asyncio.sleep(0.01)


def activate(manager: Any) -> None:
    """runnerの周回と同じ処理を、管理を閉じるまで裏で進める。  pyfltr: allow-comment"""

    async def monitor() -> None:
        while manager._close_task is None:
            await manager._process_auto_resume()
            await asyncio.sleep(0.01)

    if manager._status_writer is not None:
        manager._status_writer.activate()
    _MONITORS[manager] = asyncio.create_task(monitor())


_MONITORS: weakref.WeakKeyDictionary[Any, asyncio.Task[None]] = weakref.WeakKeyDictionary()


async def show(manager: Any, session_id: str, *, verbose: bool = False, delivery_id: str | None = None) -> dict[str, Any]:
    """担当の行を、runnerがDBへ書く形から公開する項目へ絞って返す。  pyfltr: allow-comment"""
    pending = manager._pending_resumes.get(session_id)
    session = (
        manager.sessions.get(session_id)
        or (None if pending is None else pending.state)
        or manager.expired_sessions.get(session_id)
        or manager.stopped_sessions.get(session_id)
    )
    if session is None:
        raise runner_client.unknown(session_id)
    fields = (*runner_client._SHOW_FIELDS, *runner_client._VERBOSE_FIELDS) if verbose else runner_client._SHOW_FIELDS
    available = getattr(session, "result_available", session.finalized_at is not None) and not session.result_delivered
    shown = runner_client._public({**status_rows._serialize_session(session), "result_available": available}, fields)
    if delivery_id is not None:
        shown["delivery"] = manager._deliveries().lookup(session_id, delivery_id)
    return shown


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
        [*manager.sessions, *manager._pending_resumes, *manager.expired_sessions, *manager.stopped_sessions]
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
        return await self.manager.start(model_type, prompt, cwd, launch_kind=mode, **options)

    async def forward(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        given = {key: value for key, value in arguments.items() if value is not None}
        if tool == "start":
            names = {"handoff_record_only": "record_only", "prompt": "instruction"}
            options = {names.get(key, key): value for key, value in given.items() if key != "handoff_from"}
            response = await self.manager.start_handoff(given["handoff_from"], **{"model_type": None, **options})
            return {
                **responses.public_start_response(response),
                "cwd": response["cwd"],
                "model_type": response["model_type"],
            }
        assert tool == "send_message"
        given.pop("previous_result_body", None)
        session_id, prompt, timeout = given.pop("session_id"), given.pop("prompt", None), given.pop("timeout")
        response = await self.manager.send_message(session_id, prompt, timeout, **given)
        public = responses.public_send_message_response(response)
        if previous := response.get("previous_result"):
            # 製品のrunnerは、前のturnの結果を応答に載せず、結果として残す。  # pyfltr: allow-comment
            public["previous_result"] = result_projection.public_result(previous)
        return public

    async def kill(self, session_id: str, timeout: float, *, stop: bool, force: bool) -> dict[str, Any]:
        return await self.manager.kill(session_id, timeout, stop, **({"force": True} if force else {}))

    async def release(self, session_id: str) -> dict[str, Any]:
        return dict(await self.manager.stop(session_id))

    async def listing(self, include_terminated: bool) -> dict[str, Any]:
        response = await listed(self.manager, include_terminated=include_terminated)
        root, _writer = self.manager.status_owner()
        if root is not None:
            response["root_session_id"] = root
        session_listing.add_activity_summary(response, session_listing.activity_summary(response["sessions"]))
        return response

    async def show(self, session_id: str, delivery_id: str | None, *, verbose: bool = False) -> dict[str, Any]:
        return await show(self.manager, session_id, verbose=verbose, delivery_id=delivery_id)


def use(monkeypatch: pytest.MonkeyPatch, manager: Any) -> None:
    """この後のツールの呼び出しを、渡した担当の管理へつなぐ。  pyfltr: allow-comment"""
    monkeypatch.setattr(mcp_tools, "_manager", lambda: mcp_tools._SELECTED_MANAGER.get() or manager)
    monkeypatch.setattr(direct_context, "current", lambda: direct_context.CURRENT.get(None) or ManagerConversation(manager))
