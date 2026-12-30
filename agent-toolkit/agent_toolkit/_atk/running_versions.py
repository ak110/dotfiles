from __future__ import annotations

import json
import pathlib
from collections.abc import Callable

from agent_toolkit._common import agents_generation_index, plugin_root_leases, state_paths

type Supports = Callable[[object, pathlib.Path], bool]


def _registry_directories() -> list[pathlib.Path]:
    services = state_paths.state_dir() / "services"
    return sorted(path.parent for path in services.glob("agents-server*/generations.json"))


def _unsupported_generation_running(supports: Supports) -> bool:
    for directory in _registry_directories():
        with agents_generation_index.locked_index(directory, write=False) as data:
            for entry in data["generations"].values():
                if supports(entry.get("version"), pathlib.Path(entry["root"])):
                    continue
                if agents_generation_index.generation_process_liveness(entry.get("process")) is not False:
                    return True
    return False


def _unsupported_plugin_copy_in_use(supports: Supports) -> bool:
    for area in plugin_root_leases.leased_areas():
        root = plugin_root_leases.completed_plugin_copy(area)
        if root is None:
            continue
        marker = json.loads((area / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER).read_text(encoding="utf-8"))
        if supports(marker.get("version"), root):
            continue
        with plugin_root_leases.plugin_root_lock(area):
            if plugin_root_leases.plugin_root_in_use(area):
                return True
    return False


def all_support(supports: Supports) -> bool:
    try:
        with plugin_root_leases.reuse_process_observation():
            return not _unsupported_generation_running(supports) and not _unsupported_plugin_copy_in_use(supports)
    except OSError, ValueError, KeyError, TypeError:
        return False
