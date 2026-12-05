"""周期の外で外部を呼ぶ実行器。統括の周期は外部（子プロセス、agents_server、Git）の完了を待たない。  pyfltr: allow-comment

周期は外部を呼ぶ仕事を鍵ごとに1つだけ受け付けて（`submit`）すぐ戻り、完了は次の周期の`harvest`で取り込む。
続き（`then`）は周期のスレッドで動くので、状態の記録は周期のスレッドだけが行う。
同じ鍵（レーン、公開、作用の列、観測）の仕事は前の仕事が終わるまで受け付けないので、鍵の中の順序は保たれ、
1つの鍵の長い待ち（`atk agents kill`の終了待ちなど）が他の鍵の配送や打ち切りの取り込みを止めない。
仕事は状態の不変な写し（`LoopState`はfrozen）を受け取り、状態を書かない。
仕事の途中でスケジューラーが止まった時と同じく、例外で終わった仕事は続きを動かさずに捨てる。
状態から決める操作は次の周期で同じ操作を受け付け直し、作用は再起動時の照会で決める。
周期のスレッドに残す外部の呼び出しと上限は`cycle_calls_test.py`が全呼び出し点から確かめる。
"""

from __future__ import annotations

import functools
import threading
import traceback
from collections.abc import Callable

CYCLE_CALL_SECONDS = 5.0
"""周期のスレッドで外部を待ってよい上限（秒）。超えうる呼び出しは仕事にする。  pyfltr: allow-comment"""


class Jobs:
    def __init__(self, wake: threading.Event) -> None:
        self._wake = wake
        self._lock = threading.Lock()
        self._running: dict[str, threading.Thread] = {}
        self._done: list[tuple[str, Callable[[], None]]] = []

    def busy(self, key: str) -> bool:
        with self._lock:
            return key in self._running

    def idle(self) -> bool:
        with self._lock:
            return not self._running and not self._done

    def submit[T](self, key: str, work: Callable[[], T], then: Callable[[T], None]) -> bool:
        """鍵の仕事が無ければ受け付けて真を返す。workは別のスレッド、thenは次の`harvest`で動く。  pyfltr: allow-comment"""
        with self._lock:
            if key in self._running:
                return False
            thread = threading.Thread(target=self._run, args=(key, work, then), name=f"loop-job {key}", daemon=True)
            self._running[key] = thread
        thread.start()
        return True

    def _run[T](self, key: str, work: Callable[[], T], then: Callable[[T], None]) -> None:
        finish: Callable[[], None] | None = None
        try:
            finish = functools.partial(then, work())
        except BaseException as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            print(f"仕事{key}が例外で終わった（結果を捨て、次の周期で照合し直す）: {type(error).__name__}: {error}", flush=True)
            if not isinstance(error, Exception):
                traceback.print_exception(error)
        with self._lock:
            del self._running[key]
            if finish is not None:
                self._done.append((key, finish))
        self._wake.set()

    def harvest(self) -> list[str]:
        """終わった仕事の続きを受付順に周期のスレッドで動かし、その鍵を返す。  pyfltr: allow-comment"""
        with self._lock:
            done, self._done = self._done, []
        for _key, finish in done:
            finish()
        return [key for key, _finish in done]

    def settle(self, timeout: float = 30.0) -> None:
        """試験用。受け付けた仕事が全て終わるまで待つ（続きは動かさない）。  pyfltr: allow-comment"""
        with self._lock:
            threads = list(self._running.values())
        for thread in threads:
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError(f"仕事{thread.name}が{timeout}秒で終わらない")
