from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import atomic_file, session_registry
from agent_toolkit._testing import legacy_status_files


def pending(kind: str, state_root: pathlib.Path | None = None) -> list[pathlib.Path]:
    return sorted(session_registry.registry_directory(state_root).glob(f"*.{kind}-request"))


def answer(request: pathlib.Path, result: Mapping[str, Any]) -> pathlib.Path:
    packet = json.loads(request.read_text(encoding="utf-8"))
    completed = request.with_suffix(f"{request.suffix}-result")
    atomic_file.atomic_write(request, json.dumps({**packet, "result": result}, ensure_ascii=False))
    request.replace(completed)
    return completed


def declare_effort_receiver(session_id: str, state_root: pathlib.Path | None = None) -> None:
    path = session_registry.registry_directory(state_root) / f"{session_id}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["effort_receiver"] = {"version": 1, "process": record["processes"][0]}
    atomic_file.atomic_write(path, json.dumps(record, ensure_ascii=False))


async def answer_releases(file: legacy_status_files.StatusFile, root: pathlib.Path) -> None:
    while True:
        for request in pending("release", root):
            packet = json.loads(request.read_text(encoding="utf-8"))
            await file.release(packet["session_id"])
            answer(request, {key: packet[key] for key in ("session_id", "record_digest")})
        await asyncio.sleep(0.01)
