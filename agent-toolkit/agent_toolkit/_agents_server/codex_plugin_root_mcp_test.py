"""Codexのplugin_root_mcpを検証する。"""

from __future__ import annotations

import pathlib

import psutil
import pytest

from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.codex_plugin_support import (
    _wait_mcp_processes,
)

# backendの内部境界を直接検証する。

pytestmark = pytest.mark.usefixtures("codex_stable_plugin_roots")


def test_wait_mcp_processes_ignores_stale_alive(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """待機がaliveとして返したidentityも、判定時に終了済みなら残存として扱わない。"""
    with late_descendant.held_process(tmp_path) as held:
        process = psutil.Process(held.pid)

        def _stale_wait(processes: list[psutil.Process], timeout: float) -> tuple[list[psutil.Process], list[psutil.Process]]:

            assert timeout == 3
            held.kill()
            held.wait()
            return [], list(processes)

        monkeypatch.setattr(psutil, "wait_procs", _stale_wait)
        _wait_mcp_processes({process.pid: process})
        assert not process.is_running()
