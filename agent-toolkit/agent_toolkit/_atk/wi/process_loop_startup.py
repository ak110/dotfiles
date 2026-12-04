import contextlib
import contextvars
import dataclasses
import sys
import threading
import time
from collections.abc import Generator

_HEARTBEAT_SECONDS = 20.0


@dataclasses.dataclass(frozen=True)
class Wait:
    name: str
    started: float

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self.started)


_current: contextvars.ContextVar[Wait | None] = contextvars.ContextVar("process_loop_startup_wait", default=None)


def current_wait() -> Wait | None:
    return _current.get()


def _heartbeat(wait: Wait, stop: threading.Event) -> None:
    while not stop.wait(_HEARTBEAT_SECONDS):
        print(f"起動待ち: {wait.name}（{wait.elapsed():.0f}秒経過）", file=sys.stderr, flush=True)


@contextlib.contextmanager
def waiting(name: str) -> Generator[None]:
    wait = Wait(name, time.monotonic())
    token = _current.set(wait)
    stop = threading.Event()
    thread = threading.Thread(target=_heartbeat, args=(wait, stop), daemon=True)
    try:
        print(f"起動待ち: {name}", file=sys.stderr, flush=True)
        thread.start()
        yield
    finally:
        stop.set()
        if thread.ident is not None:
            thread.join()
        _current.reset(token)
    print(f"起動準備済み: {name}（{wait.elapsed():.0f}秒）", file=sys.stderr, flush=True)
