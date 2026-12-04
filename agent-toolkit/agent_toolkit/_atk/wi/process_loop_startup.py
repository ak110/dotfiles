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


class Notice:
    def __init__(self) -> None:
        self.closed = threading.Event()
        self._lock = threading.Lock()

    def write(self, message: str) -> None:
        with self._lock:
            if not self.closed.is_set():
                print(message, file=sys.stderr, flush=True)

    def close(self, message: str | None = None) -> None:
        with self._lock:
            if not self.closed.is_set():
                self.closed.set()
                if message is not None:
                    print(message, file=sys.stderr, flush=True)


def _heartbeat(wait: Wait, notice: Notice) -> None:
    while not notice.closed.wait(_HEARTBEAT_SECONDS):
        notice.write(f"起動待ち: {wait.name}（{wait.elapsed():.0f}秒経過）")


@contextlib.contextmanager
def waiting(name: str, *, notice: Notice | None = None) -> Generator[None]:
    wait = Wait(name, time.monotonic())
    token = _current.set(wait)
    notice = Notice() if notice is None else notice
    thread = threading.Thread(target=_heartbeat, args=(wait, notice), daemon=True)
    try:
        notice.write(f"起動待ち: {name}")
        thread.start()
        yield
        notice.close(f"起動準備済み: {name}（{wait.elapsed():.0f}秒）")
    finally:
        notice.close()
        if thread.ident is not None:
            thread.join()
        _current.reset(token)
