import asyncio
import time
import typing

from agent_toolkit._atk.serve import request_parts

_ID_HEADER = b"x-atk-write-id"
_AGE_HEADER = b"x-atk-write-age"
_ASK_PATH = "/api/write-answers/"
_FOUND_HEADER = b"X-Atk-Write-Answer"
_KEEP_SECONDS = 7200.0
_CLOCK_MARGIN_SECONDS = 5.0


class WriteReplay:
    def __init__(self, inner: typing.Any) -> None:
        self._inner = inner
        self._writes: dict[bytes, tuple[float, asyncio.Task[list[dict[str, typing.Any]]]]] = {}
        self._started = time.monotonic()

    async def __call__(self, scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        headers = {name.lower(): value for name, value in scope.get("headers", ())}
        if scope["type"] == "http" and scope["method"] == "GET":
            path = request_parts.route_path(scope)
            if path.startswith(_ASK_PATH):
                await self._tell(path.removeprefix(_ASK_PATH).encode(), send)
                return
        write = headers.get(_ID_HEADER)
        if scope["type"] != "http" or write is None:
            await self._inner(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        if (known := self._writes.get(write)) is not None:
            task = known[1]
        else:
            if self._forgotten(headers.get(_AGE_HEADER)):
                await request_parts.respond(send, 409, request_parts.RESTARTED)
                return
            now = time.monotonic()
            for key in [key for key, (at, old) in self._writes.items() if old.done() and now - at > _KEEP_SECONDS]:
                del self._writes[key]
            task = asyncio.create_task(self._answer(scope, bytes(body)))
            self._writes[write] = now, task
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        for message in await asyncio.shield(task):
            await send(message)

    async def _tell(self, write: bytes, send: typing.Any) -> None:
        if (known := self._writes.get(write)) is None:
            await request_parts.respond(send, 404, {"error": "この操作の記録がありません。"}, (_FOUND_HEADER, b"none"))
            return
        for message in await asyncio.shield(known[1]):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", ()), (_FOUND_HEADER, b"kept")]}
            await send(message)

    def _forgotten(self, age: bytes | None) -> bool:
        if age is None or not age.isdigit():
            return False
        return time.monotonic() - self._started < int(age) / 1000 + _CLOCK_MARGIN_SECONDS

    async def _answer(self, scope: dict[str, typing.Any], body: bytes) -> list[dict[str, typing.Any]]:
        request: list[dict[str, typing.Any]] = [{"type": "http.request", "body": body, "more_body": False}]
        answer: list[dict[str, typing.Any]] = []
        answered = asyncio.Event()

        # Quartは、応答を終えても切断が届くまで要求の処理を終えない。 pyfltr: allow-comment(外部制約)
        async def receive() -> dict[str, typing.Any]:
            if request:
                return request.pop()
            await answered.wait()
            return {"type": "http.disconnect"}

        async def collect(message: dict[str, typing.Any]) -> None:
            answer.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                answered.set()

        await self._inner(scope, receive, collect)
        return answer
