from __future__ import annotations

import pathlib
from collections.abc import Sequence

from agent_toolkit._common import module_launch

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


def argv(args: Sequence[str]) -> list[str]:
    return module_launch.command(PLUGIN_ROOT, "agent_toolkit.atk", *args, options=("-X", "faulthandler"))
