"""オーケストレーターへ期日で渡す定期の仕事と、オーケストレーターが記録する前回の実施時刻。  pyfltr: allow-comment

期日は起こしの間隔と分け、仕事ごとに前回の実施（オーケストレーターの記録）から数える。
記録はオーケストレーターが`atk wi process-loop periodic-done`で`periodic.json`へ書き、スーパーバイザーは読むだけにする。
スーパーバイザーの`state.json`と分けるのは、スーパーバイザーとオーケストレーターが同じファイルを書き合って更新を失わないためである。
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import time
from typing import Any

from agent_toolkit._atk.loop import state_file
from agent_toolkit._common import file_lock
from agent_toolkit._common.atomic_file import atomic_write

FILE = "periodic.json"
INTERVAL_SECONDS = 1800.0
"""定期の仕事の既定の間隔。  pyfltr: allow-comment

`atk wi check-alerts`の定期確認の省略間隔（`process_loop_alerts.PERIODIC_INTERVAL_SECONDS`）もこの値を使う。
省略間隔が仕事の間隔より長いと、期日に実行しても照会が省略されたまま実施を記録するため、大小の関係を試験で固定する。
"""


@dataclasses.dataclass(frozen=True)
class Job:
    key: str
    title: str
    action: str
    interval: float = INTERVAL_SECONDS


JOBS: tuple[Job, ...] = (
    Job(
        "dotfiles-update",
        "自ホストのdotfilesの更新",
        "追跡系統の上流が適用済みの版より進んでいればupdate-dotfilesを実行し、終了コードと稼働版を確かめる",
    ),
    Job(
        "alerts",
        "CI失敗とIssue・PRの確認",
        "巡回対象の各リポジトリでatk wi check-alertsを1回ずつ実行し、CI失敗と取り込んだIssue・PRを処理へ回す",
    ),
    Job(
        "publication",
        "公開待ちと放置されたレーンの点検",
        "統合済みで未公開の変更と片付いていないレーンを確かめ、公開担当の起動か片付けを判断する",
    ),
    Job(
        "queue",
        "キューの再判定",
        "atk wi listで新着のAWI・回答済みのUWI・期限を過ぎた候補を確かめ、着手するかを判定する",
    ),
)
KEYS = tuple(job.key for job in JOBS)


def interval_text(keys: list[str]) -> str:
    """指定した仕事の次の期日までの間隔を表示用の文にする。  pyfltr: allow-comment"""
    minutes = sorted({int(job.interval // 60) for job in JOBS if job.key in keys})
    return "・".join(f"{value}分" for value in minutes) + "後"


def read(directory: pathlib.Path) -> dict[str, float]:
    """仕事ごとの前回の実施時刻（epoch秒）。

    読めない記録と不正な値は無いものとして扱い、次の起こしで渡し直す。  pyfltr: allow-comment
    """
    try:
        raw = json.loads((directory / FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    done: dict[str, float] = {}
    for key in KEYS:
        item: Any = raw.get(key)
        at = item.get("at") if isinstance(item, dict) else None
        if isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= at <= 8.64e12:
            done[key] = float(at)
    return done


def record(directory: pathlib.Path, session_id: str | None, keys: list[str], at: float | None = None) -> None:
    """現在のオーケストレーターが、済ませた仕事の実施時刻を記録する。  pyfltr: allow-comment

    他の会話からは記録を変えずに失敗する。
    """
    if state_file.current(directory, session_id) is None:
        raise ValueError("定期の仕事の記録は現在のオーケストレーターの会話から行う")
    unknown = [key for key in keys if key not in KEYS]
    if unknown or not keys:
        raise ValueError(f"定期の仕事の名前は{'・'.join(KEYS)}のどれかを指定する")
    stamp = time.time() if at is None else at
    lock_path = directory / "periodic.lock"
    with lock_path.open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            try:
                current = json.loads((directory / FILE).read_text(encoding="utf-8"))
            except FileNotFoundError, ValueError:
                current = {}
            if not isinstance(current, dict):
                current = {}
            for key in keys:
                current[key] = {"at": stamp, "session_id": session_id}
            atomic_write(directory / FILE, json.dumps(current, ensure_ascii=False))
        finally:
            file_lock.release_lock(handle)
