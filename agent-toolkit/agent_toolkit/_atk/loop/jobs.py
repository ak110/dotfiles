"""周期の外で外部を呼ぶ実行器。統括の周期は外部（子プロセス、agents_server、Git）の完了を待たない。  pyfltr: allow-comment

周期は外部を呼ぶ仕事を鍵ごとに1つだけ受け付けて（`submit`）すぐ戻り、完了は次の周期の`harvest`で取り込む。
続き（`then`）は周期のスレッドで動くので、状態の記録は周期のスレッドだけが行う。
鍵は受け付けてから`harvest`が続きを動かし終えるまで予約する。仕事が終わってもその結果を状態へ畳み込むまでは、
状態はまだ同じ操作・作用を求めるので、その間に受け付け直すと同じ外部の作用（通知など）が二度実行される。
鍵の中の順序は保たれ、1つの鍵の長い待ち（`atk agents kill`の終了待ちなど）が他の鍵の配送や打ち切りの取り込みを止めない。
仕事は状態の不変な写し（`LoopState`はfrozen）を受け取り、状態を書かない。
例外で終わった仕事は続きを動かさずに鍵だけ空ける。状態から決める操作は次の周期で同じ操作を受け付け直し、
作用は再起動時の照会で決める。
配布物の世代が変わったら`drain`で作用の列（停止の報告と通知に要る）以外の受付を閉じ、受け付けた仕事が終わって`idle`になった区切りで起動し直す。
停止では`close`で受付を閉じ、仕事の中の子を止めて、上限まで終わりを待つ。仕事は`process_tree.cancel_scope`の中で動くので、
`process_tree.run_with_timeout`で起動する子（atk、通知、Gitラッパーのgitとその子孫）は呼び出しの層を問わず止まる。
周期のスレッドに残す外部の呼び出しと上限は`cycle_calls_test.py`が全呼び出し点から確かめる。
"""

from __future__ import annotations

import functools
import threading
import time
import traceback
from collections.abc import Callable

from agent_toolkit._common import process_tree

CYCLE_CALL_SECONDS = 5.0
"""周期のスレッドで外部を待ってよい上限（秒）。超えうる呼び出しは仕事にする。  pyfltr: allow-comment"""


class Jobs:
    def __init__(self, wake: threading.Event) -> None:
        self._wake = wake
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._accepting: frozenset[str] | None = None
        """受け付ける鍵。Noneは全ての鍵を受け付ける。  pyfltr: allow-comment"""
        self._reserved: dict[str, threading.Thread] = {}
        """受け付けてから続きを動かし終えるまでの鍵と、その仕事のスレッド。  pyfltr: allow-comment"""
        self._done: list[tuple[str, Callable[[], None] | None]] = []

    def busy(self, key: str) -> bool:
        with self._lock:
            return key in self._reserved

    def idle(self) -> bool:
        with self._lock:
            return not self._reserved

    def submit[T](self, key: str, work: Callable[[], T], then: Callable[[T], None]) -> bool:
        """鍵が空いていれば受け付けて真を返す。workは別のスレッド、thenは次の`harvest`で動く。  pyfltr: allow-comment"""
        with self._lock:
            if key in self._reserved or (self._accepting is not None and key not in self._accepting):
                return False
            thread = threading.Thread(target=self._run, args=(key, work, then), name=f"loop-job {key}", daemon=True)
            self._reserved[key] = thread
        thread.start()
        return True

    def _run[T](self, key: str, work: Callable[[], T], then: Callable[[T], None]) -> None:
        finish: Callable[[], None] | None = None
        try:
            with process_tree.cancel_scope(self._cancelled):
                result = work()
            finish = functools.partial(then, result)
        except BaseException as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            print(f"仕事{key}が例外で終わった（結果を捨て、次の周期で照合し直す）: {type(error).__name__}: {error}", flush=True)
            if not isinstance(error, Exception):
                traceback.print_exception(error)
        with self._lock:
            self._done.append((key, finish))
        self._wake.set()

    def harvest(self) -> list[str]:
        """終わった仕事の続きを受付順に周期のスレッドで動かし、その鍵を空けて返す。  pyfltr: allow-comment"""
        with self._lock:
            done, self._done = self._done, []
        for key, finish in done:
            try:
                if finish is not None:
                    finish()
            finally:
                with self._lock:
                    del self._reserved[key]
        return [key for key, _finish in done]

    def drain(self, *keep: str) -> None:
        """keep以外の鍵の受付を閉じる。受け付けた仕事は止めずに終わりと続きを待つ。  pyfltr: allow-comment"""
        with self._lock:
            self._accepting = frozenset(keep)

    def close(self, timeout: float) -> list[str]:
        """受付を閉じ、仕事の中の子を止め、仕事のスレッドの終わりを上限まで待つ。終わらなかった鍵を返す。  pyfltr: allow-comment

        続きは動かさない（停止の後に状態を書かない）。終わらなかった仕事はデーモンのスレッドとしてプロセスと終わり、
        その操作は次の起動で状態から受け付け直すか、作用の照会で決める。
        """
        with self._lock:
            self._accepting = frozenset()
            self._cancelled.set()
            threads = dict(self._reserved)
        deadline = time.monotonic() + timeout
        for thread in threads.values():
            thread.join(max(0.0, deadline - time.monotonic()))
        return [key for key, thread in threads.items() if thread.is_alive()]

    def settle(self, *keys: str, timeout: float = 30.0) -> None:
        """試験用。受け付けた仕事（keysを渡せばその鍵の仕事）が終わるまで待つ（続きは動かさない）。  pyfltr: allow-comment"""
        with self._lock:
            threads = [thread for key, thread in self._reserved.items() if not keys or key in keys]
        for thread in threads:
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError(f"仕事{thread.name}が{timeout}秒で終わらない")
