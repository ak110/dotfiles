"""停止時に結果を破棄できる照会を、既定executorの終了待ちから外す。  pyfltr: allow-comment"""

import asyncio
import concurrent.futures
import contextvars
import os
import threading
from collections.abc import Callable

THREAD_NAME = "atk-serve-read"
_SLOTS = threading.BoundedSemaphore(min(32, (os.process_cpu_count() or 1) + 4))


async def run[**P, R](function: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
    """終わりを待たずにプロセスが終わるため、途中で終わっても保存した内容が矛盾しない処理だけに使う。  pyfltr: allow-comment"""
    result: concurrent.futures.Future[R] = concurrent.futures.Future()

    def invoke() -> None:
        if not result.set_running_or_notify_cancel():
            return
        try:
            result.set_result(function(*args, **kwargs))
        except BaseException as error:  # noqa: BLE001  # 呼び出し元のタスクへ例外をそのまま返す
            result.set_exception(error)

    # 既定executorと同じ上限を保ち、要求が切れても実際の読み取りが終わるまで枠を使う。  # pyfltr: allow-comment
    while not _SLOTS.acquire(blocking=False):
        await asyncio.sleep(0.025)
    result.add_done_callback(lambda _: _SLOTS.release())
    try:
        threading.Thread(target=invoke, name=THREAD_NAME, daemon=True, context=contextvars.copy_context()).start()
    except BaseException:
        result.cancel()
        raise
    return await asyncio.wrap_future(result)
