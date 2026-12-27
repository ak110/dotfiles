import asyncio
import collections.abc
import dataclasses
import logging
import typing

import pytilpack.sse

from agent_toolkit._atk.serve import runtime as _runtime
from agent_toolkit._atk.serve.notice_queue import NoticeQueue

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class Kind:
    name: str
    subscribe: collections.abc.Callable[[], collections.abc.Awaitable[NoticeQueue]]
    unsubscribe: collections.abc.Callable[[NoticeQueue], collections.abc.Awaitable[None]]
    render: collections.abc.Callable[[str], tuple[str, str]] = lambda payload: ("message", payload)


async def stream(kinds: collections.abc.Sequence[Kind], shutdown: asyncio.Event) -> typing.AsyncGenerator[str]:
    # 送信が遅れている間の通知を種類ごとの`NoticeQueue`でまとめるため、ここには1件だけ置く。
    # pyfltr: allow-comment(判断の理由)
    outgoing: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue(maxsize=1)
    tasks = [
        asyncio.create_task(_stop(shutdown, outgoing)),
        asyncio.create_task(_beat(outgoing)),
        *(asyncio.create_task(_relay(kind, outgoing)) for kind in kinds),
    ]
    try:
        while (item := await outgoing.get()) is not None:
            event, data = item
            yield str(pytilpack.sse.SSE(event=event, data=data))
    finally:
        for task in tasks:
            task.cancel()
        # `gather`と違い、ここが取り消されても、各タスクの購読の解除は最後まで進む。 pyfltr: allow-comment(判断の理由)
        await asyncio.wait(tasks)


async def _stop(shutdown: asyncio.Event, outgoing: asyncio.Queue[tuple[str, str] | None]) -> None:
    await shutdown.wait()
    await outgoing.put(None)


async def _beat(outgoing: asyncio.Queue[tuple[str, str] | None]) -> None:
    while True:
        await asyncio.sleep(_runtime.SSE_HEARTBEAT_SEC)
        await outgoing.put(("heartbeat", "{}"))


async def _relay(kind: Kind, outgoing: asyncio.Queue[tuple[str, str] | None]) -> None:
    loop = asyncio.get_running_loop()
    delay = _runtime.SUBSCRIBE_RETRY_SEC
    while True:
        started = loop.time()
        try:
            queue = await kind.subscribe()
            try:
                await outgoing.put((f"{kind.name}.subscribed", "{}"))
                while True:
                    event, data = kind.render(await queue.get())
                    await outgoing.put((f"{kind.name}.{event}", data))
            finally:
                await kind.unsubscribe(queue)
        except Exception:  # noqa: BLE001  # 1つの種類の失敗で、接続とほかの種類を止めない
            logger.exception("更新通知の購読に失敗しました。間隔を空けて購読し直します: %s", kind.name)
            # 取り消しの途中で解除に失敗すると、取り消しがこの例外に置き換わる。 pyfltr: allow-comment(外部制約)
            if (task := asyncio.current_task()) is not None and task.cancelling():
                return
        if loop.time() - started >= _runtime.SUBSCRIBE_RETRY_MAX_SEC:
            delay = _runtime.SUBSCRIBE_RETRY_SEC
        await outgoing.put((f"{kind.name}.failed", "{}"))
        await asyncio.sleep(delay)
        delay = min(_runtime.SUBSCRIBE_RETRY_MAX_SEC, delay * 2)
