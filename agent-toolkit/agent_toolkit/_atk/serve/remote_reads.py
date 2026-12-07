"""要求と切り離して始めるSSH先の読み取りを持ち、サーバーの停止時にその終わりを待つ。

読み取りは別スレッドでsshを起動し、タスクを取り消してもスレッドは止まらない。
停止処理が終わりを待たないと、停止の後もsshの起動が続く。  pyfltr: allow-comment
"""

import asyncio
import typing

import quart

READ_SECONDS = 20
OBSERVE_USAGE_SECONDS = 100
OBSERVE_MODEL_CATALOG_SECONDS = 60

STOP_SECONDS = float(READ_SECONDS + max(OBSERVE_USAGE_SECONDS, OBSERVE_MODEL_CATALOG_SECONDS) + READ_SECONDS)
"""読み取り1回が順に実行するSSHの操作（OSの判別、設定の取得、対応の確認）の上限の和。  pyfltr: allow-comment"""

_APP_KEY = "atk_remote_reads"


class Stopped(OSError):
    pass


class _Reads:
    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[typing.Any]] = set()
        self.stopping = False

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
        raise Stopped("atk serveの停止中のため、SSH先の読み取りを始めません")
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    reads.tasks.add(task)
    task.add_done_callback(reads.settle)
    return await asyncio.shield(task)


async def stop(app: quart.Quart) -> None:
    reads = _reads(app)
    reads.stopping = True
    if not reads.tasks:
        return
    _done, remaining = await asyncio.wait(set(reads.tasks), timeout=STOP_SECONDS)
    for task in remaining:
        task.cancel()
    if remaining:
        app.logger.warning("SSH先の読み取り%d件が%.0f秒以内に終わりませんでした", len(remaining), STOP_SECONDS)
