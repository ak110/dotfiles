from __future__ import annotations

import asyncio
import json
import os
import pathlib
import runpy
import socket
import sys
import threading
from collections.abc import Callable
from typing import Any

import watchdog.utils
from pyfltr.command import execution_slot

from agent_toolkit._common.atomic_file import atomic_write

_WAIT_MARKER_ENV = "ATK_VERIFICATION_TEST_WAIT_MARKER"


def observe_wait_completion(marker: pathlib.Path) -> None:
    original = execution_slot.hold

    def observed_hold(*, on_wait: Any = None, **kwargs: Any) -> Any:
        def waiting(owner: execution_slot.SlotOwner | None) -> None:
            if on_wait is not None:
                on_wait(owner)
            marker.touch()

        return original(on_wait=waiting, **kwargs)

    execution_slot.hold = observed_hold


def pyfltr_subprocess_wait_observer(root: pathlib.Path) -> Callable[[dict[str, str], str], dict[str, str]]:
    bootstrap = root / "pyfltr-wait-observer"
    bootstrap.mkdir()
    (bootstrap / "sitecustomize.py").write_text(
        f"""\
import os
from pathlib import Path
import sys

if Path(sys.argv[0]).stem.casefold() == "pyfltr":
    from agent_toolkit._testing.verification_acceptance_support import observe_wait_completion
    observe_wait_completion(Path(os.environ[{_WAIT_MARKER_ENV!r}]))
""",
        encoding="utf-8",
    )

    def environment(base: dict[str, str], label: str) -> dict[str, str]:
        pythonpath = [str(bootstrap)]
        if inherited := base.get("PYTHONPATH"):
            pythonpath.append(inherited)
        return {
            **base,
            "PYTHONPATH": os.pathsep.join(pythonpath),
            _WAIT_MARKER_ENV: str(root / f"{label}.waiting"),
        }

    return environment


def _entry(root: pathlib.Path, label: str, argv: list[str]) -> None:
    if _WAIT_MARKER_ENV not in os.environ:
        observe_wait_completion(root / f"{label}.waiting")
    if argv[0] == "-m":
        sys.argv = argv[1:]
        runpy.run_module(argv[1], run_name="__main__", alter_sys=True)
    else:
        sys.argv = argv
        runpy.run_path(argv[0], run_name="__main__")


async def _serve(root: pathlib.Path, failure: bool) -> None:
    from agent_toolkit._atk import serve_config as config  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.serve import app, plans, sessions, state, wi_operations  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    class _OfflineOperations(wi_operations.Operations):
        def sync(self) -> bool:
            return True

        def background_sync(self, stop: threading.Event, *, archive: bool = False) -> bool | None:
            del archive
            return None if stop.is_set() else False

    existing_threads = set(threading.enumerate())
    notes = root / "notes"
    plan_root = root / "plans"
    plan_root.mkdir()
    watched = state.ServeState(notes)
    observed_threads: list[threading.Thread] = []
    reserved = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        reserved.bind(("127.0.0.1", 0))
        port = int(reserved.getsockname()[1])
        async with watched:
            application = app.create_app(
                notes,
                config.ServeConfig("127.0.0.1", port),
                watched,
                operations=_OfflineOperations(notes),
                plans_context=plans.create_context(root=plan_root, hostname="acceptance"),
                sessions_context=sessions.create_context(
                    hostname="acceptance", claude_home=root / "claude", codex_home=root / "codex"
                ),
            )

            async def shutdown() -> None:
                observed_threads.extend(
                    thread
                    for thread in threading.enumerate()
                    if thread not in existing_threads and isinstance(thread, watchdog.utils.BaseThread)
                )
                assert all(thread.is_alive() for thread in observed_threads)
                atomic_write(root / "serve.ready", json.dumps({"port": port}))
                deadline = asyncio.get_running_loop().time() + 40
                while not (root / "serve.release").exists():
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError("serveの停止指示が届かない")
                    await asyncio.sleep(0.01)
                watched.request_shutdown()

            await application.run_task(f"fd://{reserved.dup().detach()}", shutdown_trigger=shutdown)
            if failure:
                raise ValueError("受入観測後の失敗")
    finally:
        reserved.close()
        stopped = [{"name": thread.name, "alive": thread.is_alive()} for thread in observed_threads]
        (root / "serve.stopped").write_text(json.dumps(stopped), encoding="utf-8")
        assert stopped and not any(item["alive"] for item in stopped)


def main() -> None:
    mode, root_value, label, *argv = sys.argv[1:]
    root = pathlib.Path(root_value)
    if mode == "entry":
        _entry(root, label, argv)
        return
    with execution_slot.hold(label=label):
        if mode == "hold":
            (root / f"{label}.ready").touch()
            sys.stdin.read()
        elif mode == "serve":
            asyncio.run(_serve(root, failure=label == "failure"))
        else:
            raise ValueError(f"試験のmodeが不正: {mode}")


if __name__ == "__main__":
    main()
