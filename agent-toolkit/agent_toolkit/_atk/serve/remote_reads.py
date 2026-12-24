"""要求と切り離して始める子プロセスの読み取り（SSH先の読み取り、手元の設定・利用枠・モデル一覧の照会）を持ち、
サーバーの停止時に子プロセスを打ち切って終わりを待つ。

読み取りは別スレッドで子プロセスを起動し、タスクを取り消してもスレッドは止まらない。
停止処理が打ち切らずに終わりを待たないと、停止の後も子プロセスが続き、`asyncio.run`の終了が
既定のexecutorのスレッドを待ってsystemdの停止の上限（`TimeoutStopSec`）を超える（2026-12-15のSIGKILL）。  pyfltr: allow-comment
"""

import asyncio
import threading
import typing

import quart

from agent_toolkit._atk.serve import read_thread
from agent_toolkit._common import process_tree

STOP_SECONDS = 3.0
"""打ち切った子プロセスの回収を待つ上限。サービスの停止の上限（TimeoutStopSec）より十分短くする。  pyfltr: allow-comment"""

_APP_KEY = "atk_remote_reads"


class Stopped(OSError):
    pass


class _Reads:
    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[typing.Any]] = set()
        self.stopping = False
        self.cancelled = threading.Event()

    def settle(self, task: asyncio.Task[typing.Any]) -> None:
        self.tasks.discard(task)
        if not task.cancelled():
            task.exception()


def _reads(app: quart.Quart) -> _Reads:
    return app.extensions.setdefault(_APP_KEY, _Reads())


async def run[T](app: quart.Quart, func: typing.Callable[..., T], /, *args: typing.Any, **kwargs: typing.Any) -> T:
    """呼び出し側が取り消されても読み取りは続き、停止処理が終わりを待つ。  pyfltr: allow-comment"""
    reads = _reads(app)
    if reads.stopping:
        raise Stopped("atk serveの停止中のため、子プロセスの読み取りを始めません")

    def call() -> T:
        try:
            with process_tree.cancel_scope(reads.cancelled):
                return func(*args, **kwargs)
        except process_tree.ProcessCancelled as error:
            raise Stopped("atk serveの停止により、子プロセスの読み取りを打ち切りました") from error

    task = asyncio.create_task(read_thread.run(call))
    reads.tasks.add(task)
    task.add_done_callback(reads.settle)
    return await asyncio.shield(task)


async def stop(app: quart.Quart) -> None:
    reads = _reads(app)
    reads.stopping = True
    reads.cancelled.set()
    if not reads.tasks:
        return
    _done, remaining = await asyncio.wait(set(reads.tasks), timeout=STOP_SECONDS)
    for task in remaining:
        task.cancel()
    if remaining:
        app.logger.warning("子プロセスの読み取り%d件が%.0f秒以内に終わりませんでした", len(remaining), STOP_SECONDS)
