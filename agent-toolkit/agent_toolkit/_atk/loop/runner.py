"""process-loopの監督（`atk wi process-loop run`）の骨組み。  pyfltr: allow-comment

監督は統括セッションの起動・起こし・交代・停止を担う（設計は`docs/development/design-process-loop-llm-orchestrator.md`）。
今は`run.lock`の取得と稼働の照会だけを持ち、監督の本体はU2で実装する。
記録は状態領域の`process-loop/supervisor/`に置き、旧スケジューラーの記録（`process-loop/`直下）は読まない。
稼働の照会（`is_running`）は`run.lock`を取らず、`runner.json`のプロセス識別が生きているかで答える。
照会が一瞬でもロックを取ると、その間の起動が稼働中と誤認して何もせずに終わるためである。
"""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any

from filelock import FileLock, Timeout

from agent_toolkit._atk import outcome
from agent_toolkit._common import state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_identity import ProcessIdentity

NOT_IMPLEMENTED = 2


def root() -> pathlib.Path:
    return state_paths.state_dir() / "process-loop" / "supervisor"


def read_heartbeat(directory: pathlib.Path) -> dict[str, Any] | None:
    try:
        value = json.loads((directory / "runner.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def is_running(directory: pathlib.Path) -> bool:
    process = (read_heartbeat(directory) or {}).get("process")
    try:
        return ProcessIdentity.parse(process).exists()
    except ValueError:
        return False


def run() -> int:
    directory = root()
    directory.mkdir(parents=True, exist_ok=True)
    lock = FileLock(directory / "run.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        pid = (read_heartbeat(directory) or {}).get("pid", "不明")
        outcome.report_success(f"監督は稼働中（PID {pid}）のため、この起動は何もしない")
        return 0
    try:
        identity = ProcessIdentity.of(os.getpid())
        atomic_write(
            directory / "runner.json",
            json.dumps({"pid": os.getpid(), "process": identity.payload() if identity else None}),
        )
        outcome.report_failure("監督は未実装（U2で実装）", next_action="監督の実装（U2）が入った版で起動する")
        return NOT_IMPLEMENTED
    finally:
        lock.release()
