from __future__ import annotations

import pathlib
import sys
from collections.abc import Sequence

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


def argv(args: Sequence[str]) -> list[str]:
    return [sys.executable, "-X", "faulthandler", "-m", "agent_toolkit.atk", *args]
