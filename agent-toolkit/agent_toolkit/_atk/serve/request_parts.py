"""画面が分けて送る大きい本文（添付など）を受け取る。

暗号化した接続ではService Workerが送信を代行し、画面は送信の進みを観測できない。
小さく分けて1つずつ応答を返すと、遅い回線で送信が続いている状態と、途絶えた状態を画面が区別できる。  pyfltr: allow-comment
"""

import asyncio
import json
import re
import typing

_PART_PATH = re.compile(r".*/api/request-parts/([A-Za-z0-9_.-]{1,64})/([0-9]{1,12})")
_PARTS_HEADER = b"x-atk-request-parts"
_PARTS_VALUE = re.compile(rb"([A-Za-z0-9_.-]{1,64});([0-9]{1,12})")
_KEEP_SECONDS = 600.0

RESTARTED = {
    "error": "atk serveが再起動したため、結果を確かめられません。追加や保存などの操作は、終わっている場合があります。"
    "最新の内容を確かめ、反映されていない時だけやり直してください。",
    "code": "shutdown",
}
"""前の起動が受け取った内容を、今の起動が知らない時の応答。画面は停止中の応答と同じに扱う。  pyfltr: allow-comment"""


class RestartedError(Exception):
    """前の起動が受け取った要求の続きで、済んでいるかを今の起動から確かめられない。  pyfltr: allow-comment"""


class RequestParts:
    """分けて届いた本文を集め、最後の要求の本文としてアプリへ渡す。  pyfltr: allow-comment"""

    def __init__(self, inner: typing.Any, body_limit: typing.Callable[[], int | None]) -> None:
        self._inner = inner
        self._body_limit = body_limit
        self._bodies: dict[str, bytearray] = {}
        self._expiries: dict[str, asyncio.TimerHandle] = {}

    async def __call__(self, scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        if scope.get("type") != "http":
            await self._inner(scope, receive, send)
            return
        if scope["method"] == "PUT" and (part := _PART_PATH.fullmatch(scope["path"])):
            await self._store(part[1], int(part[2]), receive, send)
            return
        value = next((value for name, value in scope["headers"] if name.lower() == _PARTS_HEADER), None)
        if value is None:
            await self._inner(scope, receive, send)
            return
        parts = _PARTS_VALUE.fullmatch(value)
        body = self._bodies.get(parts[1].decode()) if parts else None
        if parts is None or body is None or len(body) != int(parts[2]):
            await _respond(send, 409, RESTARTED)
            return
        self._keep(parts[1].decode())
        # 空の本文を残すと、アプリが後から受け取って本文の続きと扱う。  pyfltr: allow-comment
        while (message := await receive()).get("more_body", False):
            pass
        if message["type"] != "http.request":
            return
        headers = [(name, item) for name, item in scope["headers"] if name.lower() not in {b"content-length", _PARTS_HEADER}]
        joined: dict[str, typing.Any] | None = {"type": "http.request", "body": bytes(body), "more_body": False}

        async def joined_receive() -> dict[str, typing.Any]:
            nonlocal joined
            if joined is None:
                return await receive()
            first, joined = joined, None
            return first

        await self._inner({**scope, "headers": [*headers, (b"content-length", str(len(body)).encode())]}, joined_receive, send)

    async def _store(self, upload: str, offset: int, receive: typing.Any, send: typing.Any) -> None:
        limit = self._body_limit()
        part = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            part += message.get("body", b"")
            if limit is not None and offset + len(part) > limit:
                await _respond(send, 413, {"error": "送る内容が大きすぎます。添付を減らしてください。"})
                return
            if not message.get("more_body", False):
                break
        body = self._bodies.get(upload, bytearray())
        if offset > len(body):
            await _respond(send, 409, RESTARTED)
            return
        # 送り直しは受け取り済みの範囲と重なるため、続きだけを足す。  pyfltr: allow-comment
        body += part[len(body) - offset :]
        self._bodies[upload] = body
        self._keep(upload)
        await _respond(send, 200, {"received": len(body)})

    def _keep(self, upload: str) -> None:
        if (timer := self._expiries.get(upload)) is not None:
            timer.cancel()
        self._expiries[upload] = asyncio.get_running_loop().call_later(_KEEP_SECONDS, self._discard, upload)

    def _discard(self, upload: str) -> None:
        del self._bodies[upload], self._expiries[upload]


async def _respond(send: typing.Any, status: int, payload: dict[str, typing.Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers = [(b"content-type", b"application/json; charset=utf-8"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})
