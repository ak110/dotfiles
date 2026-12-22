from __future__ import annotations

import pytest

from agent_toolkit._agents_server import runner_client


@pytest.fixture(autouse=True)
def _start_on_current_side(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """模擬エンジンを使う試験の起動が、別プロセスの実エンジンへ渡らないようにする。  pyfltr: allow-comment"""
    if request.node.get_closest_marker("runner_start") is None:
        monkeypatch.setattr(runner_client, "_starts_legacy", lambda: True)
