"""判定は起動の層（`_agents_server`）にあり、前の層の`_atk`からはimportできないため、使う時に読み込む。
入口に取得元を登録させない。
定時の仕事のように`atk.py`を通らずに始まるプロセスで登録が漏れ、点検ごと失敗したためである。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import importlib
from typing import Any, Protocol, cast


class Admissions(Protocol):
    def evaluate(self, model_type: str) -> list[Any]: ...

    def next_candidate(self, admissions: list[Any]) -> Any | None: ...

    def claude_new_work_block(self) -> Any | None: ...

    def claude_usage_recovered(self, limit_type: str | None, since: float, model_type: str) -> bool: ...


def admissions() -> Admissions:
    return cast("Admissions", importlib.import_module("agent_toolkit._agents_server.launch_admission"))
