"""統括画面の最新の機械集計。会話の起動・配送は行わない。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import subprocess
import threading
import time
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Sequence
from typing import Any

import quart

from agent_toolkit._atk import claude_connection, codex_connection, config, status_resources
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.loop import runner
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.serve.shell_routes import json_no_store
from agent_toolkit._atk.wi.constants import OBSERVATION_ONLY_RESUME_LINE
from agent_toolkit._common import claude_quota_guard, codex_reserve, status_reader
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

INTERVAL = 1800
WINDOW = 10800
clock = time.time


def _history(notes: pathlib.Path, now: float, *, observations: bool = False) -> tuple[dict[str, int], dict[str, int]] | None:
    args = [
        "log",
        f"--since=@{int(now - WINDOW)}",
        "--max-count=257",
        "--format=%x1e%ct%x00%s",
        "--name-status",
        "--no-renames",
        "-z",
        "--diff-filter=AM",
    ]
    if observations:
        args += ["-G", OBSERVATION_ONLY_RESUME_LINE]
    try:
        result = git.run(
            [*args, "HEAD", "--"],
            cwd=notes,
            capture_output=True,
            timeout=5,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            recover_stale_lock=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if result.returncode or len(result.stdout) > 512 * 1024 or result.stdout.count(b"\x1e") > 256:
        return None
    added: dict[str, int] = {}
    changed: dict[str, int] = {}
    for block in result.stdout.split(b"\x1e")[1:]:
        raw_stamp, _, rest = block.partition(b"\0")
        title, _, paths = rest.partition(b"\0")
        fields = paths.strip(b"\n\0").split(b"\0") if paths.strip(b"\n\0") else []
        if not raw_stamp.isdigit() or len(fields) % 2:
            return None
        stamp = int(raw_stamp)
        if stamp > now:
            continue
        for change, raw in zip(fields[::2], fields[1::2], strict=True):
            path = pathlib.PurePosixPath(raw.decode("utf-8", errors="surrogateescape"))
            if not DATED_NAME.fullmatch(path.name):
                continue
            if change == b"A":
                added[path.name] = min(stamp, added.get(path.name, stamp))
            if observations or (title.startswith(b"chore: process ") and title.endswith(b" (adopted)")):
                changed[path.name] = max(stamp, changed.get(path.name, stamp))
    return added, changed


def _rotation_times(state: dict[str, Any]) -> list[float] | None:
    rows = state.get("orchestrators")
    if not isinstance(rows, list):
        return None
    result = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        if row.get("predecessor"):
            stamp = row.get("started_at")
            if not isinstance(stamp, int | float) or isinstance(stamp, bool):
                return None
            result.append(stamp)
    return result


def _usage(now: float) -> dict[str, str | bool | None]:
    def guard() -> str | bool | None:
        if config.resolve_mutable_setting("claude_worker_quota_guard") != "true":
            return False
        _, forecast = claude_quota_guard.observed(now=now)
        if claude_quota_guard.exceeds_threshold(forecast):
            return f"週次のペース保護（閾値 {claude_quota_guard.THRESHOLD_PERCENT}%）"
        return False if forecast.kind == "sufficient" else None

    reserve = codex_reserve.observed(now=now)
    return {"Claude": guard(), "Codex": None if reserve is None else reserve.describe() if reserve.reached else False}


def _alternatives(usage: dict[str, str | bool | None]) -> dict[str, list[str] | None]:
    try:
        claude = claude_connection.candidates("delegate").connections
        codex = codex_connection.provider_entries("delegate")
        connections = {
            "claude": {item.kind for item in claude},
            "codex": {kind for kind, _ in codex} if codex_connection.managed() else {"inherit"},
        }
        labels = {
            "inherit": "既定の接続",
            "subscription": "サブスクリプション",
            "credits": "クレジット",
            "payg": "予算内の従量課金",
        }
        result: dict[str, list[str] | None] = {}
        for stage in ("execute", "review", "review_fast", "chores", "chores_fast", "write"):
            found = set()
            for engine, _, _ in config.parse_unresolved_model_candidates(stage):
                if engine not in connections:
                    found.add(engine)
                    continue
                for kind in connections[engine]:
                    if kind not in {"inherit", "subscription"} or usage[engine.capitalize()] is False:
                        found.add(f"{engine.capitalize()}・{labels[kind]}")
            result[stage] = sorted(found) if found or all(value is not None for value in usage.values()) else None
        return result
    except OSError, ValueError:
        return {"工程別": None}


def _orchestrator_stopped(state: dict[str, Any] | None, running: bool | None) -> bool | None:
    if state is None:
        return None
    owner, session = state.get("supervisor_id"), state.get("orchestrator")
    if running is False or session is None:
        return True
    if not isinstance(owner, str) or not isinstance(session, str):
        return None
    snapshot = status_reader.load_root(owner)
    if snapshot.failures or session not in snapshot.sessions:
        return None
    status = snapshot.sessions[session].get("status")
    if status in {"failed", "interrupted", "stopped"}:
        return True
    if status in {"starting", "running", "pending", "completed"}:
        return False
    return None


def _count(times: Sequence[float] | None, now: float, window: int) -> int | None:
    return None if times is None else sum(now - window < stamp <= now for stamp in times)


def _queue(operations: wi_operations.Operations) -> list[dict[str, object]] | None:
    try:
        rows, warnings = operations.process_loop_queue()
    except OSError, ValueError:
        return None
    return None if warnings or any(row["kind"] == "unknown" for row in rows) else rows


def collect(operations: wi_operations.Operations, directory: pathlib.Path, now: float, previous: int | None) -> dict[str, Any]:
    state = loop_judgment.read_object(directory / "state.json")
    lane_ids = loop_judgment.lanes((state or {}).get("supervisor_id"))
    judgment = loop_judgment.read_object(directory / "judgment.json")
    queue = _queue(operations)
    history = _history(operations.private_notes, now)
    observation_history = _history(operations.private_notes, now, observations=True)
    added, adopted = (None, None) if history is None else (list(history[0].values()), list(history[1].values()))
    ready = None if queue is None else sum(row["ready"] is True for row in queue)
    unanswered = None if queue is None else sum(row["answered"] is False for row in queue)
    waiting = (
        None
        if queue is None or observation_history is None
        else [
            stamp
            for row in queue
            if row["awaiting_observation"] is True and (stamp := observation_history[1].get(str(row["filename"]))) is not None
        ]
    )
    merge: Counter[str] = Counter()
    if queue is not None:
        for row in queue:
            if row["kind"] == "awi" and row.get("merge_branch"):
                if row["state"] == "inbox" and row["ready"] is True:
                    merge["ready"] += 1
                if row["state"] in {"hold", "processing"}:
                    merge[str(row["state"])] += 1

    rotations = _rotation_times(state) if state is not None else None
    try:
        usage = _usage(now)
    except OSError, ValueError:
        usage = {"Claude": None, "Codex": None}
    pressure = status_resources.queue_pressure(now)
    load = status_resources.load_pressure()
    heartbeat = directory / "runner.json"
    running = None if heartbeat.exists() and runner.read_heartbeat(directory) is None else runner.is_running(directory)
    new_hour = _count(added, now, 3600)
    rotation_count = _count(rotations, now, INTERVAL)
    backlog = None if ready is None or new_hour is None or previous is None else ready - new_hour >= previous
    reason = (judgment or {}).get("lane_reason")
    if isinstance(reason, dict):
        reason = {**reason, "current": None if lane_ids is None else sorted(lane_ids) == reason.get("lanes")}
    return {
        "at": now,
        "windows": [
            {
                "adopted": _count(adopted, now, window),
                "observation": _count(waiting, now, window),
                "added": _count(added, now, window),
                "rotations": _count(rotations, now, window),
            }
            for window in (INTERVAL, WINDOW)
        ],
        "ready": ready,
        "merge": None if queue is None else {key: merge[key] for key in ("ready", "hold", "processing")},
        "lanes": None if lane_ids is None else len(lane_ids),
        "unanswered": unanswered,
        "usage": usage,
        "alternatives": _alternatives(usage),
        "pressure": pressure,
        "load": load,
        "reason": reason,
        "judgment": (judgment or {}).get("action"),
        "actions": {
            **{
                f"{engine}のサブスクリプション委譲の停止": None if value is None else bool(value)
                for engine, value in usage.items()
            },
            "監督の停止": None if running is None else not running,
            "オーケストレーターの停止": _orchestrator_stopped(state, running),
            "回答待ちのUWI": None if unanswered is None else unanswered > 0,
            "検証枠の飽和": None if pressure is None else pressure[1] >= 3 * pressure[0] or pressure[2] >= 900,
            "CPUの飽和": None if load is None else load[0] >= 2 * load[1],
            "交代の多発": None if rotation_count is None else rotation_count >= 2,
            "残りが減らない": False if ready == 0 else backlog,
        },
    }


class Samples:
    def __init__(self, sample: Callable[[float, int | None], dict[str, Any]]) -> None:
        self._sample = sample
        self._lock = threading.Lock()
        self._rows: dict[int, dict[str, Any]] = {}

    def get(self, now: float) -> dict[str, Any]:
        bucket = int(now) // INTERVAL
        with self._lock:
            if bucket not in self._rows:
                previous = self._rows.get(bucket - 2, {}).get("ready")
                self._rows[bucket] = self._sample(bucket * INTERVAL, previous)
                self._rows = {key: value for key, value in self._rows.items() if bucket - 2 <= key <= bucket}
            return self._rows[bucket]


def register(app: quart.Quart, operations: wi_operations.Operations) -> None:
    samples = Samples(lambda now, previous: collect(operations, runner.root(), now, previous))

    @app.get("/api/process-loop/status")
    async def process_loop_status() -> quart.Response:
        return json_no_store(await asyncio.to_thread(samples.get, clock()))

    async def sample_boundaries() -> None:
        while True:
            now = clock()
            await asyncio.to_thread(samples.get, now)
            await asyncio.sleep(max(0, (int(now) // INTERVAL + 1) * INTERVAL - clock()))

    @app.while_serving
    async def sample_while_serving() -> AsyncGenerator[None]:
        task = asyncio.create_task(sample_boundaries())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
