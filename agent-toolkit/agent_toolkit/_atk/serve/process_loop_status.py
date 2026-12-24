from __future__ import annotations

import dataclasses
import logging
import threading
import time
from collections.abc import Callable
from typing import TypedDict

lazy import quart

from agent_toolkit._atk.loop import host_status, orchestrator_status, repository_counts, runner, throughput
from agent_toolkit._atk.loop_state import drain, state_file
from agent_toolkit._atk.serve import process_loop_remote, read_thread, wi_operations
lazy from agent_toolkit._atk.serve import loop_observations
lazy from agent_toolkit._atk.serve.sessions_models import SessionsContext
lazy from agent_toolkit._atk.serve.shell_routes import json_no_store

logger = logging.getLogger(__name__)

REPOSITORIES_INTERVAL = 60
clock = time.time


class _CachedThroughput(throughput.Throughput):
    boundary_ready: int | None


class _HostStatus(host_status.Status):
    host: str | None


class _Repositories(TypedDict):
    repositories: list[repository_counts.Repository]


class Samples:
    def __init__(self, sample: Callable[[float, int | None], throughput.Throughput]) -> None:
        self._sample = sample
        self._lock = threading.Lock()
        self._rows: dict[int, _CachedThroughput] = {}

    def get(self, now: float) -> _CachedThroughput:
        bucket = int(now) // throughput.INTERVAL
        with self._lock:
            if bucket not in self._rows:
                at_boundary = int(now) == bucket * throughput.INTERVAL
                previous = self._rows.get(bucket - 2, {}).get("boundary_ready") if at_boundary else None
                row = self._sample(bucket * throughput.INTERVAL, previous)
                cached: _CachedThroughput = {**row, "boundary_ready": row.get("ready") if at_boundary else None}
                if any(window["adopted_regular"] is None for window in row["windows"]):
                    return cached
                self._rows[bucket] = cached
                self._rows = {key: value for key, value in self._rows.items() if bucket - 2 <= key <= bucket}
            return self._rows[bucket]


def register(app: quart.Quart, operations: wi_operations.Operations, context: SessionsContext) -> None:
    store = loop_observations.register(app, context, runner.root)
    local = Samples(lambda now, _previous: throughput.throughput(operations.private_notes, now))

    async def sample(host: str) -> _HostStatus:
        now = clock()
        if host:
            at = int(now) // throughput.INTERVAL * throughput.INTERVAL
            remote = await process_loop_remote.read(context, host, process_loop_remote.STATUS, {"at": at, "previous": None})
            row = remote["status"]
            actions = row.get("actions", {})
            recent = row.get("windows", [{}])[0]
            return {
                "host": host,
                "at": row["at"],
                "windows": [{"adopted_regular": recent.get("adopted_regular")}],
                "orchestrator_status": row.get("orchestrator_status"),
                "actions": {"スーパーバイザーの停止": actions.get("スーパーバイザーの停止")},
                "drain": row.get("drain"),
                "publishes": row.get("publishes", []),
            }
        counts = await read_thread.run(local.get, now)
        state = await read_thread.run(state_file.read, runner.root())
        running = await read_thread.run(state_file.is_running, runner.root())
        return {
            "host": None,
            "at": int(now) // throughput.INTERVAL * throughput.INTERVAL,
            "windows": [{"adopted_regular": counts["windows"][0]["adopted_regular"]}],
            "orchestrator_status": await read_thread.run(orchestrator_status.orchestrator_display, state, running),
            "actions": {"スーパーバイザーの停止": not running},
            "drain": await read_thread.run(drain.view, runner.root(), state),
            "publishes": await read_thread.run(drain.published_here),
        }

    async def count(host: str) -> _Repositories:
        try:
            rows = (
                (await process_loop_remote.read(context, host, process_loop_remote.REPOSITORIES, {}))["repositories"]
                if host
                else await read_thread.run(
                    repository_counts.repositories, operations.private_notes, operations.scan_entries, clock()
                )
            )
            if rows is None or any("counts" not in row for row in rows):
                raise ValueError("件数を読めない")
        except Exception:
            if store.get("loop-repositories", host).error is None:
                logger.warning("process_loop_repositories_unavailable host=%s", host, exc_info=True)
            raise
        return {"repositories": rows}

    store.register("loop-status", sample, 10, lambda: store.loop_hosts)
    store.register("loop-repositories", count, REPOSITORIES_INTERVAL, lambda: store.loop_hosts, watched_only=True)

    @app.get("/api/process-loop/repositories")
    async def process_loop_repositories() -> quart.Response:
        host = process_loop_remote.select(loop_observations.places(store), quart.request.args.get("place"))
        entry = store.get("loop-repositories", host or "")
        if entry.error is not None:
            return json_no_store({"host": host, "state": "unavailable"})
        if entry.value is None:
            return json_no_store({"host": host, "state": "reading"})
        return json_no_store({"host": host, "state": "ok", **entry.value})

    @app.get("/api/process-loop/status")
    async def process_loop_status() -> quart.Response:
        places = loop_observations.places(store)
        host = process_loop_remote.select(places, quart.request.args.get("place")) or ""
        entry = store.get("loop-status", host)
        if entry.value is None:
            response = json_no_store({"error": "稼働状況を取得中です"})
            response.status_code = 503
            return response
        lost = any(item.host == host and not item.answered for item in places)
        return json_no_store(
            {
                **entry.value,
                "stale": lost or entry.error is not None or store.get("loop-host").error is not None,
                "places": [dataclasses.asdict(item) for item in places],
            }
        )
