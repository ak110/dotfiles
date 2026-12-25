"""常駐する`atk serve`の、停止の指定と稼働中のプロセスの記録。

依存環境の準備より前に動く`serve_windows_service.py`も使うため、標準ライブラリだけに依存する。

停止は、止める間だけ置く1つの目印で伝える。
Windowsには、画面を持たない別プロセスへ終了を頼むシグナルがない。
名前付きの同期オブジェクトは、SSHと画面のログオンで名前空間が分かれて届かない。
目印は「止めている」という状態なので、起動の途中のどこで置かれても、待受の前後で見落とさない。
pyfltr: allow-comment(外部制約)
"""

import contextlib
import dataclasses
import json
import os
import pathlib
from collections.abc import Generator
from typing import Literal

from agent_toolkit._common import file_lock, json_file, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

SERVICE_ENV = "AGENT_TOOLKIT_SERVE_SERVICE"
StoppedBy = Literal["user", "update"]
_LOCK_WAIT_SECONDS = 2.0


@dataclasses.dataclass(frozen=True)
class Running:
    pid: int
    started: float
    service: bool


def directory() -> pathlib.Path:
    return state_paths.state_dir() / "serve"


def stopped_path() -> pathlib.Path:
    """`libexec/atk_serve_service.ps1`と共有する。 pyfltr: allow-comment(連動先)"""
    return directory() / "service-stopped"


def launcher_record() -> pathlib.Path:
    return directory() / "service.json"


def server_record(port: int) -> pathlib.Path:
    return directory() / f"running-{port}.json"


def is_stopped() -> bool:
    """読まずに有無だけを見るので、Windowsで書き込みや削除と重なっても失敗しない。 pyfltr: allow-comment(外部制約)"""
    return stopped_path().exists()


def stopped_by() -> StoppedBy | None:
    try:
        text = stopped_path().read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return "user" if text == "user" else "update"


def mark_stopped(by: StoppedBy) -> None:
    stopped_path().parent.mkdir(parents=True, exist_ok=True)
    atomic_write(stopped_path(), by)


def clear_stopped() -> None:
    stopped_path().unlink(missing_ok=True)


def read(record: pathlib.Path) -> Running | None:
    value = json_file.read_object(record) or {}
    pid, started = value.get("pid"), value.get("started")
    if not isinstance(pid, int) or isinstance(pid, bool) or not isinstance(started, int | float):
        return None
    return Running(pid, float(started), value.get("service") is True)


def _write(record: pathlib.Path, started: float, *, service: bool) -> None:
    atomic_write(record, json.dumps({"pid": os.getpid(), "started": started, "service": service}))


@contextlib.contextmanager
def hold(record: pathlib.Path, *, started: float, service: bool, subject: str, next_action: str) -> Generator[None]:
    """Windowsではhypercornの`SO_REUSEADDR`により同じポートで2つ待ち受けられるため、ポートの使用中に頼らず排他する。
    pyfltr: allow-comment(外部制約)
    """
    record.parent.mkdir(parents=True, exist_ok=True)
    with record.with_suffix(".lock").open("a+b") as lock:
        try:
            file_lock.acquire_with_deadline(
                lambda: file_lock.acquire_lock(lock, blocking=False), timeout=_LOCK_WAIT_SECONDS, poll_interval=0.1
            )
        except OSError as error:
            raise ActionableError(Check.OWNER.explain(f"{subject}は既に動いている"), next_action=next_action) from error
        try:
            _write(record, started, service=service)
            yield
        finally:
            record.unlink(missing_ok=True)
            file_lock.release_lock(lock)
