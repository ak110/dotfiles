from __future__ import annotations

import pathlib
from collections.abc import Callable
from typing import Any, TypedDict

import quart

from agent_toolkit._atk.loop_state import state_file
from agent_toolkit._atk.serve import process_loop_remote as remote
from agent_toolkit._atk.serve import read_thread, retained
from agent_toolkit._atk.serve.process_loop_transcript import MAX_PAGE_LIMIT, Cursor
from agent_toolkit._atk.serve.sessions_models import SessionsContext

TRANSCRIPT_INTERVAL = 30.0
"""追記の通知が届かない時（別の端末の監視が始められないか、一部の場所を監視できない）にも、新しい発話を読む間隔の秒数。
pyfltr: allow-comment(判断の理由)
"""


class _Places(TypedDict):
    places: tuple[remote.RunningPlace, ...]


class _Transcript(TypedDict, total=False):
    host: str
    events: list[dict[str, Any]]


def register(app: quart.Quart, context: SessionsContext, directory: Callable[[], pathlib.Path]) -> retained.Observations:
    store = retained.for_app(app)
    if "loop-host" in store.sources:
        return store

    async def locate(_host: str) -> _Places:
        local = await read_thread.run(state_file.is_running, directory())
        found = await remote.running_places(context, local, places(store))
        hosts = tuple(item.host for item in found) or ("",)
        if hosts != store.loop_hosts:
            store.loop_hosts = hosts
            await store.configure()
        return {"places": found}

    store.register("loop-host", locate, 10)
    return store


def places(store: retained.Observations) -> tuple[remote.RunningPlace, ...]:
    return (store.get("loop-host").value or {}).get("places", ())


def active(store: retained.Observations, requested: str | None = None) -> str | None:
    return remote.select(places(store), requested)


def register_history(store: retained.Observations, context: SessionsContext, directory: Callable[[], pathlib.Path]) -> None:
    async def read(host: str, op: str) -> dict[str, Any]:
        if host:
            return await remote.read(context, host, op, {})
        return await read_thread.run(remote.payload, op, {}, directory())

    async def reports(host: str) -> dict[str, Any]:
        return await read(host, remote.REPORTS)

    async def directives(host: str) -> dict[str, Any]:
        value = await read(host, remote.DIRECTIVES)
        if value.get("lane_reason_state") in {"ok", "none"}:
            return value
        reason = value.get("lane_reason_error", "相手のatkが理由を返さない。相手のatkを更新する")
        return retained.PartialValue(value, [f"段取りを読めない: {reason}"])

    async def transcript(host: str) -> _Transcript:
        if not host:
            return {}
        previous = store.get("loop-log", host).value or {}
        rows = previous.get("events", [])
        last = rows[-1]["position"] if rows else None
        before = None
        pages = []
        while True:
            page = await remote.read(
                context, host, remote.TRANSCRIPT, {"before": before, "limit": MAX_PAGE_LIMIT, "after": last}
            )
            events = page["events"]
            if last and any(event["position"] == last for event in events):
                pages.append([event for event in events if event["position"] > last])
                pages.append(rows)
                break
            pages.append(events)
            if not page.get("before") or page["before"] == before:
                break
            before = page["before"]
        return {"host": host, "events": [event for group in reversed(pages) for event in group]}

    def record_changed(host: str) -> None:
        store.request("loop-log", host)

    def host_connected(host: str) -> None:
        for kind in ("loop-status", "loop-reports", "loop-directives", "loop-repositories", "loop-log"):
            store.request(kind, host)
        store.request("loop-host")

    context.state.record_changed = record_changed
    context.state.host_connected = host_connected
    store.register("loop-reports", reports, 10, lambda: store.loop_hosts)
    store.register("loop-directives", directives, 10, lambda: store.loop_hosts)
    store.register("loop-log", transcript, TRANSCRIPT_INTERVAL, lambda: store.loop_hosts, watched_only=True)


def page_for(
    store: retained.Observations, host: str, before: Cursor | None, limit: int
) -> tuple[list[dict[str, Any]], str | None]:
    rows = (store.get("loop-log", host).value or {}).get("events", [])
    end = len(rows)
    if before:
        while end and tuple(rows[end - 1]["position"][:2]) >= (before.generation, before.offset):
            end -= 1
    start = max(0, end - limit)
    while start and rows[start]["position"][2]:
        start -= 1
    return rows[start:end], str(Cursor(*rows[start]["position"][:2])) if start else None
