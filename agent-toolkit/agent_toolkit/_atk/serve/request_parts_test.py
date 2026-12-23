import json
import typing

import pytest

from agent_toolkit._atk.serve import request_parts


async def _call(
    app: request_parts.RequestParts, method: str, path: str, body: bytes = b"", headers: tuple[tuple[bytes, bytes], ...] = ()
) -> tuple[int, typing.Any]:
    sent: list[dict[str, typing.Any]] = []

    async def receive() -> dict[str, typing.Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, typing.Any]) -> None:
        sent.append(message)

    await app({"type": "http", "method": method, "path": path, "headers": list(headers)}, receive, send)
    return sent[0]["status"], json.loads(sent[1]["body"])


async def _echo(scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
    body = (await receive())["body"].decode()
    length = dict(scope["headers"])[b"content-length"].decode()
    await request_parts._respond(send, 200, {"body": body, "length": length})


@pytest.mark.asyncio
async def test_parts_are_joined_once_even_when_resent_with_other_sizes() -> None:
    app = request_parts.RequestParts(_echo, lambda: 10)
    parts = "/base/api/request-parts/id/"
    assert await _call(app, "PUT", parts + "0", b"abcd") == (200, {"received": 4})
    # 応答を失った後は、小さく分け直して同じ位置から送る。  # pyfltr: allow-comment
    assert await _call(app, "PUT", parts + "0", b"ab") == (200, {"received": 4})
    assert await _call(app, "PUT", parts + "2", b"cdef") == (200, {"received": 6})
    for _ in range(2):
        joined = await _call(app, "POST", "/api/entries", headers=((b"X-Atk-Request-Parts", b"id;6"),))
        assert joined == (200, {"body": "abcdef", "length": "6"})
    assert (await _call(app, "PUT", parts + "6", b"ghijk"))[0] == 413


@pytest.mark.asyncio
async def test_parts_lost_by_a_restart_are_not_treated_as_a_failure() -> None:
    app = request_parts.RequestParts(_echo, lambda: None)
    expected = (409, request_parts.RESTARTED)
    assert await _call(app, "PUT", "/api/request-parts/id/4", b"ef") == expected
    assert await _call(app, "POST", "/api/entries", headers=((b"x-atk-request-parts", b"id;6"),)) == expected
