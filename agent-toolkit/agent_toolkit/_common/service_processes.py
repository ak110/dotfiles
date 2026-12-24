from __future__ import annotations

import itertools
import os
import re
from collections.abc import Mapping
from pathlib import Path

import psutil

from agent_toolkit._common import process_identity, process_tree, storage_locations


def _serves(arguments: list[str], services: Path) -> bool:
    return any(
        (program.endswith(".py") or program == "agent_toolkit._agents_server.service")
        and Path(namespace).parent == services
        and re.fullmatch(r"agents-server(?:-elevated|-standard)?(?:-isolated-[0-9a-f]{64})?", Path(namespace).name)
        for program, namespace in itertools.pairwise(arguments)
    )


def _state_base(environment: Mapping[str, str]) -> str | None:
    if root := environment.get(storage_locations.STORAGE_ROOT_ENV):
        return str(Path(root) / "state")
    return environment.get("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME")


def targets(state_base: Path) -> list[tuple[int, psutil.Process, process_identity.ProcessIdentity]]:
    services = state_base / "agent-toolkit" / "services"
    services_text = str(services)
    found = []
    for listed in psutil.process_iter():
        try:
            process = psutil.Process(listed.pid)
            arguments = process.cmdline()
            if not arguments or not any(services_text in arg or "agents_server_mcp.py" in arg for arg in arguments):
                continue
            priority: int | None = None
            if _serves(arguments, services):
                priority = 1 if "--agents-service" in arguments else 2
            elif any(Path(arg).name == "agents_server_mcp.py" for arg in arguments[1:]) and _state_base(
                process.environ()
            ) == str(state_base):
                priority = 0
            if priority is not None and process.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                found.append((priority, process, process_identity.ProcessIdentity.capture(process)))
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
    return sorted(found, key=lambda target: target[0])


def stop(state_base: Path) -> None:
    initial = targets(state_base)
    if not initial:
        return
    for priority in range(3):
        with process_tree.ProcessIdentityPins() as pins:
            owned = []
            candidates = initial if priority == 0 else targets(state_base)
            for order, process, identity in candidates:
                if order != priority:
                    continue
                try:
                    if not identity.matches(process):
                        continue
                except psutil.NoSuchProcess:
                    continue
                if not pins.retain(process):
                    raise RuntimeError(f"管理サービスの世代を保持できない: {identity}")
                owned.append(process)
            if owned:
                result = process_tree.stop_tree(None, known=owned, pins=pins)
                if result.residual or result.unresolved:
                    raise RuntimeError(result.descriptions())
    remaining = targets(state_base)
    if remaining:
        raise RuntimeError(f"回収後も管理サービスが残っている: {[identity for _, _, identity in remaining]}")
