"""runnerの担当の起動の記録（`agent_toolkit._agents_server.peer_sessions`）を、レーンの集計が受け取る口。

記録を読む処理は後の層（`_agents_server`）の状態の型を使い、前の層の`_atk`からはimportできない。
取得元を使う時に読み込む理由は`launch_admission_port`と同じである。
pyfltr: allow-comment
"""

from __future__ import annotations

import importlib
import pathlib
from typing import Any


def launch_records(state_root: pathlib.Path) -> dict[str, dict[str, Any]]:
    """会話のIDごとに、登録簿と同じ項目の記録を返す。  pyfltr: allow-comment"""
    return importlib.import_module("agent_toolkit._agents_server.peer_sessions").launch_records(state_root)
