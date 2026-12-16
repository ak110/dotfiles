"""スーパーバイザーの移動と発話の変更を、画面の購読とは別に監視する。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import Callable
from typing import Any

import quart

from agent_toolkit._atk.loop import state_file
from agent_toolkit._atk.serve import process_loop_remote as remote
from agent_toolkit._atk.serve import retained
from agent_toolkit._atk.serve.process_loop_transcript import MAX_PAGE_LIMIT, Cursor
from agent_toolkit._atk.serve.sessions_models import SessionsContext


def register(app: quart.Quart, context: SessionsContext, directory: Callable[[], pathlib.Path]) -> retained.Observations:
    store = retained.for_app(app)
    if "loop-host" in store.sources:
        return store

    async def locate(_host: str) -> dict[str, Any]:
        local = await asyncio.to_thread(state_file.is_running, directory())
        previous = (store.get("loop-host").value or {}).get("host")
        host = await remote.supervisor_host(context, local, previous)
        if previous != host:
            await store.reset_supervisor()
        return {"host": host, "running": local or host is not None}

    store.register("loop-host", locate, 10)
    return store


def active(store: retained.Observations) -> str | None:
    return (store.get("loop-host").value or {}).get("host")


def register_history(store: retained.Observations, context: SessionsContext) -> None:
    async def reports(_host: str) -> dict[str, Any]:
        host = active(store)
        if not host:
            return {}
        return await remote.read(context, host, remote.REPORTS, {})

    async def directives(_host: str) -> dict[str, Any]:
        host = active(store)
        if not host:
            return {}
        return await remote.read(context, host, remote.DIRECTIVES, {})

    async def transcript(_host: str) -> dict[str, Any]:
        host = active(store)
        if not host:
            return {}
        previous = store.get("loop-log").value or {}
        rows = previous.get("events", [])
        last = rows[-1]["position"] if rows else None
        before = None
        pages = []
        while True:
            page = await remote.read(context, host, remote.TRANSCRIPT, {"before": before, "limit": MAX_PAGE_LIMIT})
            events = page["events"]
            if last and events and events[0]["position"] <= last <= events[-1]["position"]:
                pages.append([event for event in events if event["position"] > last])
                pages.append(rows)
                break
            pages.append(events)
            if not page.get("before") or page["before"] == before:
                break
            before = page["before"]
        return {"host": host, "events": [event for group in reversed(pages) for event in group]}

    def record_changed(host: str) -> None:
        if host == active(store):
            store.request("loop-log")

    context.state.record_changed = record_changed
    store.register("loop-reports", reports, 10)
    store.register("loop-directives", directives, 10)
    store.register("loop-log", transcript, None)


def page_for(store: retained.Observations, before: Cursor | None, limit: int) -> tuple[list[dict[str, Any]], str | None]:
    rows = (store.get("loop-log").value or {}).get("events", [])
    end = len(rows)
    if before:
        while end and tuple(rows[end - 1]["position"][:2]) >= (before.generation, before.offset):
            end -= 1
    start = max(0, end - limit)
    while start and rows[start]["position"][2]:
        start -= 1
    return rows[start:end], str(Cursor(*rows[start]["position"][:2])) if start else None
