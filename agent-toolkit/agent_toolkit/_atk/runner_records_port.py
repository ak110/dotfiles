"""runnerの担当の起動の記録（`agent_toolkit._agents_server.peer_sessions`）を、レーンの集計が受け取る口。

記録を読む処理は後の層（`_agents_server`）の状態の型を使い、前の層の`_atk`からはimportできないため、入口が取得元を登録する。
登録する場所と読み込みを遅らせる理由は`launch_admission_port`と同じである。
pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib
from collections.abc import Callable
from typing import Any

type _Source = Callable[[pathlib.Path], dict[str, dict[str, Any]]]

_source: _Source | None = None


def register(source: _Source) -> None:
    global _source  # noqa: PLW0603
    _source = source


def launch_records(state_root: pathlib.Path) -> dict[str, dict[str, Any]]:
    """会話のIDごとに、登録簿と同じ項目の記録を返す。  pyfltr: allow-comment"""
    if _source is None:
        raise RuntimeError("担当の記録の取得元が登録されていない。atkの入口（atk.py）から起動する")
    return _source(state_root)
