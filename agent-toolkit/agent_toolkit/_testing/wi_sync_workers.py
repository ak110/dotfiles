import contextlib
import os
import pathlib
import signal
import subprocess
import types
from collections.abc import Iterator
from typing import Any

import pytest

from agent_toolkit._atk.wi import background_sync
from agent_toolkit._common.windows_job import WindowsJob, start_owned_process
from agent_toolkit._testing import isolation


@pytest.fixture(name="sync_workers")
def _sync_workers(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> Iterator[list[subprocess.Popen]]:
    workers: list[subprocess.Popen] = []

    with contextlib.ExitStack() as stack:
        job = stack.enter_context(WindowsJob()) if os.name == "nt" else None

        def start(args: list[str], **kwargs: Any) -> subprocess.Popen:
            kwargs.pop("start_new_session")
            kwargs.pop("creationflags")
            worker = start_owned_process(args, job=job, **kwargs)
            workers.append(worker)
            return worker

        worker_subprocess = types.SimpleNamespace(**vars(subprocess))
        worker_subprocess.Popen = start
        monkeypatch.setattr(background_sync, "subprocess", worker_subprocess)
        isolation.allow_owned_background_sync(monkeypatch, tmp_path)
        try:
            yield workers
        finally:
            try:
                if job is not None:
                    if workers:
                        job.terminate()
                else:
                    for worker in workers:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(worker.pid, signal.SIGKILL)
            finally:
                unreaped = []
                for worker in workers:
                    try:
                        worker.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        unreaped.append(worker.pid)
                assert not unreaped, f"同期workerを回収できない: {unreaped}"
