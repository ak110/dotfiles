"""起動の判定（`agent_toolkit._agents_server.launch_admission`）を、表示と監査が受け取る口。

`atk config usage`・`atk wi process-loop status`・`atk serve`・監査は、起動と同じ判定の結果を出す。
判定は起動の層（`_agents_server`）にあり、前の層の`_atk`からはimportできないため、使う時に読み込む。
入口に取得元を登録させない。定時の仕事のように`atk.py`を通らずに始まるプロセスで登録が漏れ、点検ごと失敗したためである。
pyfltr: allow-comment
"""

from __future__ import annotations

import importlib
from typing import Any, Protocol, cast


class Admissions(Protocol):
    """判定が持つ関数。`agent_toolkit._agents_server.launch_admission`が満たす。  pyfltr: allow-comment"""

    def evaluate(self, model_type: str) -> list[Any]:
        """新しい作業を始める時の候補ごとの可否を、起動が試す順に返す。  pyfltr: allow-comment"""
        ...

    def next_candidate(self, admissions: list[Any]) -> Any | None:
        """`evaluate`の結果のうち、起動が使う候補を返す。  pyfltr: allow-comment"""
        ...

    def claude_new_work_block(self) -> object | None:
        """process-loopの新しい作業をClaudeで始める時に、利用枠の保護が止める理由を返す。  pyfltr: allow-comment"""
        ...

    def claude_usage_recovered(self, limit_type: str | None, since: float, model_type: str) -> bool:
        """`since`から待っているClaudeの枠が、解除予定より前に回復したかを、古い観測を取り直して返す。  pyfltr: allow-comment"""
        ...


def admissions() -> Admissions:
    """起動の判定を返す。  pyfltr: allow-comment"""
    return cast("Admissions", importlib.import_module("agent_toolkit._agents_server.launch_admission"))
