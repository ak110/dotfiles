from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path

from agent_toolkit._common import service_processes, windows_job

_RECOVERY_SECONDS = 40
_JANITOR_ENTRY = (
    "import pathlib, sys; sys.stdin.buffer.read(); "
    "from agent_toolkit._common import service_processes; "
    "service_processes.stop(pathlib.Path(sys.argv[1]))"
)


@contextlib.contextmanager
def guard(state_base: Path) -> Generator[None]:
    with subprocess.Popen(
        [sys.executable, "-c", _JANITOR_ENTRY, str(state_base.resolve())],
        stdin=subprocess.PIPE,
        close_fds=True,
        start_new_session=os.name != "nt",
        creationflags=windows_job.CREATE_NEW_PROCESS_GROUP | windows_job.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as janitor:
        assert janitor.stdin is not None
        try:
            yield
        finally:
            janitor.stdin.close()
            try:
                status = janitor.wait(timeout=_RECOVERY_SECONDS)
            except subprocess.TimeoutExpired:
                janitor.kill()
                raise
            assert status == 0, f"試験用サービスの回収に失敗: {state_base} (終了コード: {status})"


if __name__ == "__main__":
    sys.stdin.buffer.read()
    service_processes.stop(Path(sys.argv[1]))
