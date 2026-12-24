"""`state.json`はスーパーバイザーだけが書くため、CLI（`glatasks_cli.py`）は依頼を置くだけにし、スーパーバイザーが次の点
検で取り込む。
スーパーバイザーは状態を保存してからファイルを消す。
読む側はファイル、状態の順に読めば、渡し済みの依頼を見落とさない。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from agent_toolkit._common.atomic_file import atomic_write

JOB = "glatasks"
FILE = "glatasks-request.json"


@dataclasses.dataclass(frozen=True)
class Request:
    at: float
    text: str


def write(directory: pathlib.Path, request: Request) -> None:
    atomic_write(directory / FILE, json.dumps(dataclasses.asdict(request), ensure_ascii=False))


def read(directory: pathlib.Path) -> Request | None:
    try:
        raw = json.loads((directory / FILE).read_text(encoding="utf-8"))
        return Request(float(raw["at"]), str(raw["text"]))
    except FileNotFoundError, ValueError, KeyError, TypeError:
        return None


def remove(directory: pathlib.Path) -> None:
    (directory / FILE).unlink(missing_ok=True)


class Counts(NamedTuple):
    unstarted: int
    running: int
    waiting: int


def count(payload: Mapping[str, Any]) -> Counts:
    tasks: Sequence[Mapping[str, Any]] = payload["tasks"]
    running = sum(task["status"] == "running" for task in tasks)
    waiting = sum(task["status"] != "running" and bool(task.get("waits_for_material")) for task in tasks)
    return Counts(len(tasks) - running - waiting, running, waiting)


def report(payload: Mapping[str, Any]) -> str | None:
    unstarted, running, waiting = count(payload)
    if not unstarted + running:
        return None
    also = f"。ほかに資料待ちが{waiting}件あり、着手しない" if waiting else ""
    return f"未完了タスクが{unstarted + running}件ある（未着手{unstarted}件、処理中{running}件）{also}"
