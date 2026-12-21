"""起動の判定（`agent_toolkit._agents_server.launch_admission`）を、表示と監査が受け取る口。

`atk config usage`・`atk wi process-loop status`・`atk serve`・監査は、起動と同じ判定の結果を出す。
判定は起動の層（`_agents_server`）にあり、前の層の`_atk`からはimportできないため、入口が判定の取得元を登録する。
登録は入口の`atk.py`と試験の隔離（`agent_toolkit._testing.isolation`）が行い、判定は使う時に初めて読み込む。
pyfltr: allow-comment
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol


class Admissions(Protocol):
    """登録する判定の取得元が持つ関数。`agent_toolkit._agents_server.launch_admission`が満たす。  pyfltr: allow-comment"""

    def evaluate(self, model_type: str) -> list[Any]:
        """新しい作業を始める時の候補ごとの可否を、起動が試す順に返す。  pyfltr: allow-comment"""
        ...

    def next_candidate(self, admissions: list[Any]) -> Any | None:
        """`evaluate`の結果のうち、起動が使う候補を返す。  pyfltr: allow-comment"""
        ...

    def claude_new_work_block(self) -> object | None:
        """process-loopの新しい作業をClaudeで始める時に、利用枠の保護が止める理由を返す。  pyfltr: allow-comment"""
        ...


_source: Callable[[], Admissions] | None = None


def register(source: Callable[[], Admissions]) -> None:
    """判定の取得元を登録する。`source`は使う時に呼び、判定の読み込みをその時まで遅らせる。  pyfltr: allow-comment"""
    global _source  # noqa: PLW0603
    _source = source


def admissions() -> Admissions:
    """登録された判定を返す。登録がなければ`RuntimeError`（表示は「判定できない」として扱う）。  pyfltr: allow-comment"""
    if _source is None:
        raise RuntimeError("起動の判定が登録されていない。atkの入口（atk.py）から起動する")
    return _source()
