"""その場で始めたGLATasksの取り込みの依頼を、スーパーバイザーへ渡すファイル。  pyfltr: allow-comment

`state.json`はスーパーバイザーだけが書くため、CLI（`glatasks_cli.py`）は依頼を置くだけにし、スーパーバイザーが次の点検で取り込む。
スーパーバイザーは状態を保存してからファイルを消す。読む側はファイル、状態の順に読めば、渡し済みの依頼を見落とさない。
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

from agent_toolkit._common.atomic_file import atomic_write

JOB = "glatasks"
FILE = "glatasks-request.json"


@dataclasses.dataclass(frozen=True)
class Request:
    at: float
    """照会を始めた時刻。次の定期の回をここから数える。  pyfltr: allow-comment"""
    text: str
    """オーケストレーターへ渡す本文。  pyfltr: allow-comment"""


def write(directory: pathlib.Path, request: Request) -> None:
    atomic_write(directory / FILE, json.dumps(dataclasses.asdict(request), ensure_ascii=False))


def read(directory: pathlib.Path) -> Request | None:
    """置かれた依頼。無いか内容が壊れていればNone。  pyfltr: allow-comment"""
    try:
        raw = json.loads((directory / FILE).read_text(encoding="utf-8"))
        return Request(float(raw["at"]), str(raw["text"]))
    except FileNotFoundError, ValueError, KeyError, TypeError:
        return None


def remove(directory: pathlib.Path) -> None:
    (directory / FILE).unlink(missing_ok=True)


def report(payload: Mapping[str, Any]) -> str | None:
    """`atk wi glatasks check --json`と同じ応答から、オーケストレーターへ渡す理由の1行を作る。渡すものがなければNone。

    pyfltr: allow-comment
    """
    tasks: Sequence[Mapping[str, Any]] = payload["tasks"]
    if not tasks:
        return None
    waiting = unstarted(payload)
    return f"未完了タスクが{len(tasks)}件ある（未着手{waiting}件、処理中{len(tasks) - waiting}件）"


def unstarted(payload: Mapping[str, Any]) -> int:
    return sum(task["status"] != "running" for task in payload["tasks"])
