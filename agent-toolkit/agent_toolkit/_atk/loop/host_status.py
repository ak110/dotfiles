from __future__ import annotations

import pathlib
from typing import Any, TypedDict

from agent_toolkit._atk.loop import orchestrator_status, throughput
from agent_toolkit._atk.loop_state import drain, state_file


class _RecentWindow(TypedDict):
    adopted_regular: int | None


class _Actions(TypedDict):
    スーパーバイザーの停止: bool | None


class Status(TypedDict):
    at: float
    windows: list[_RecentWindow]
    orchestrator_status: str | None
    actions: _Actions
    drain: dict[str, Any] | None
    publishes: list[str]


def collect(notes: pathlib.Path, directory: pathlib.Path, now: float) -> Status:
    state = state_file.read(directory)
    counts = throughput.throughput(notes, now)
    heartbeat = directory / "runner.json"
    running = None if heartbeat.exists() and state_file.read_heartbeat(directory) is None else state_file.is_running(directory)
    return {
        "at": now,
        "windows": [{"adopted_regular": counts["windows"][0]["adopted_regular"]}],
        "orchestrator_status": orchestrator_status.orchestrator_display(state, running),
        "actions": {"スーパーバイザーの停止": None if running is None else not running},
        "drain": drain.view(directory, state),
        "publishes": drain.published_here(),
    }
