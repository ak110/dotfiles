"""判定は起動の層（`_agents_server`）にあり、前の層の`_atk`からはインポートできないため、使う時に読み込む。
入口に取得元を登録させない。
定時の仕事のように`atk.py`を通らずに始まるプロセスで登録が漏れ、点検ごと失敗したためである。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import datetime
import importlib
from typing import Any, Protocol, cast

from agent_toolkit._common import stop_reasons


class Admission(Protocol):
    @property
    def candidate(self) -> tuple[str, str, str]: ...

    @property
    def payment(self) -> str: ...

    @property
    def reason(self) -> str | None: ...

    @property
    def retry_at(self) -> datetime.datetime | None: ...


class Admissions(Protocol):
    def evaluate(self, model_type: str, *, now: float | None = None) -> list[Any]: ...

    def connection_stops(self, model_type: str, now: float) -> list[stop_reasons.ConnectionStop]: ...

    def next_candidate(self, admissions: list[Any]) -> Any | None: ...

    def claude_new_work_block(self) -> Any | None: ...

    def assignment_block(self) -> Any | None: ...

    def refresh_codex(self) -> bool: ...

    def claude_usage_recovered(self, limit_type: str | None, since: float, model_type: str) -> bool: ...


def admissions() -> Admissions:
    return cast("Admissions", importlib.import_module("agent_toolkit._agents_server.launch_admission"))
