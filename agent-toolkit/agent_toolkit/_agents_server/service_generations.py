from __future__ import annotations

import contextlib
import json
import pathlib
import re
from contextlib import AbstractContextManager
from typing import cast

from agent_toolkit._agents_server import service_transport, service_types
from agent_toolkit._common import agents_generation_index

_LOAD_SUFFIX = ".load.json"


def _ready_process(path: pathlib.Path) -> str | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    process = record.get("process") if isinstance(record, dict) else None
    if not isinstance(process, str) or not re.fullmatch(r"[1-9][0-9]{0,9}:[0-9]{1,20}", process):
        raise ValueError(f"受付記録のprocess欄が不正: {path.name}")
    return process


class GenerationRegistry:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory

    def _locked(self, *, write: bool = True) -> AbstractContextManager[service_types.GenerationIndex]:
        return cast(
            "AbstractContextManager[service_types.GenerationIndex]",
            agents_generation_index.locked_index(self.directory, write=write),
        )

    def current(self) -> service_types.PublishedGeneration | None:
        return cast("service_types.PublishedGeneration | None", agents_generation_index.current_generation(self.directory))

    def generations(self) -> dict[str, service_types.GenerationEntry]:
        with self._locked(write=False) as data:
            return {name: entry.copy() for name, entry in data["generations"].items()}

    def forget_exited(self) -> int:
        removed = 0
        with self._locked(write=False) as data:
            candidates = []
            for name, entry in data["generations"].items():
                if name == data["current"]:
                    continue
                process = entry.get("process")
                if process and (not entry.get("ready") or service_transport.process_alive(process)):
                    continue
                receipt = self.directory / f"{name}.json"
                ready_process = _ready_process(receipt)
                if not process and ready_process is None:
                    continue
                if ready_process != process and agents_generation_index.generation_process_alive(ready_process):
                    continue
                candidates.append((name, receipt, ready_process, not process or ready_process == process))

            for name, receipt, expected, remove_receipt in candidates:
                try:
                    if _ready_process(receipt) != expected:
                        continue
                except OSError, ValueError:
                    continue
                found = False
                if remove_receipt:
                    with contextlib.suppress(OSError):
                        receipt.unlink()
                        found = True
                with contextlib.suppress(OSError):
                    (self.directory / (name + _LOAD_SUFFIX)).unlink()
                    found = True
                removed += found
        return removed
