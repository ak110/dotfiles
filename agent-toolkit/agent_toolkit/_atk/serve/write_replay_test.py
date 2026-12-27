from __future__ import annotations

import asyncio
import json
import typing

import pytest

from agent_toolkit._atk.serve import request_parts, write_replay


class _Counter:
    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        self.finish = asyncio.Event()

    async def __call__(self, _scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        self.bodies.append((await receive())["body"])
        await self.finish.wait()
        await request_parts.respond(send, 200, {"count": len(self.bodies)})


async def _write(app: write_replay.WriteReplay, ident: bytes | None, *, age: bytes | None = None) -> tuple[int, typing.Any]:
    sent: list[dict[str, typing.Any]] = []
    parts = [b"text", b"body"]

    async def receive() -> dict[str, typing.Any]:
        return {"type": "http.request", "body": parts.pop(), "more_body": bool(parts)}

    async def send(message: dict[str, typing.Any]) -> None:
        sent.append(message)

    headers = [(name, value) for name, value in ((b"X-Atk-Write-Id", ident), (b"X-Atk-Write-Age", age)) if value is not None]
    await app({"type": "http", "method": "POST", "path": "/any/write", "headers": headers}, receive, send)
    return sent[0]["status"], json.loads(sent[1]["body"])


@pytest.mark.asyncio
async def test_write_runs_once_when_its_connection_is_lost_before_or_after_it_finishes() -> None:
    inner = _Counter()
    app = write_replay.WriteReplay(inner)
    lost = asyncio.create_task(_write(app, b"one"))
    while not inner.bodies:
        await asyncio.sleep(0)
    lost.cancel()
    resent = asyncio.create_task(_write(app, b"one", age=b"100"))
    await asyncio.sleep(0)
    inner.finish.set()
    assert await resent == (200, {"count": 1})
    assert await _write(app, b"one", age=b"200") == (200, {"count": 1})
    assert inner.bodies == [b"bodytext"]
    assert await _write(app, b"two") == (200, {"count": 2})


@pytest.mark.asyncio
async def test_write_sent_before_a_restart_is_not_run_again() -> None:
    inner = _Counter()
    inner.finish.set()
    app = write_replay.WriteReplay(inner)
    assert await _write(app, b"one", age=b"60000") == (409, request_parts.RESTARTED)
    assert not inner.bodies


@pytest.mark.asyncio
async def test_answers_are_kept_by_age_and_not_by_count() -> None:
    inner = _Counter()
    inner.finish.set()
    app = write_replay.WriteReplay(inner)
    await _write(app, b"first")
    for number in range(300):
        await _write(app, f"other-{number}".encode())
    assert await _write(app, b"first", age=b"0") == (200, {"count": 1})


async def _ask(app: write_replay.WriteReplay, ident: bytes, prefix: str = "") -> tuple[int, bytes, typing.Any]:
    sent: list[dict[str, typing.Any]] = []

    async def receive() -> dict[str, typing.Any]:
        raise AssertionError("尋ねる要求の本文は読まない")

    async def send(message: dict[str, typing.Any]) -> None:
        sent.append(message)

    path = f"{prefix}/api/write-answers/{ident.decode()}"
    await app({"type": "http", "method": "GET", "root_path": prefix, "path": path, "headers": []}, receive, send)
    return sent[0]["status"], dict(sent[0]["headers"])[b"X-Atk-Write-Answer"], json.loads(sent[1]["body"])


@pytest.mark.asyncio
async def test_asking_never_runs_a_write_and_waits_for_a_running_one() -> None:
    inner = _Counter()
    app = write_replay.WriteReplay(inner)
    assert (await _ask(app, b"one"))[:2] == (404, b"none")
    assert not inner.bodies
    write = asyncio.create_task(_write(app, b"one"))
    while not inner.bodies:
        await asyncio.sleep(0)
    left, asked = (asyncio.create_task(_ask(app, b"one")) for _ in range(2))
    await asyncio.sleep(0)
    left.cancel()
    await asyncio.sleep(0)
    assert not asked.done()
    inner.finish.set()
    assert await asked == (200, b"kept", {"count": 1})
    assert await write == (200, {"count": 1})
    assert await _ask(app, b"one") == (200, b"kept", {"count": 1})
    assert await _write(app, b"one", age=b"0") == (200, {"count": 1})
    assert len(inner.bodies) == 1


@pytest.mark.parametrize("prefix", ["", "/atk"])
@pytest.mark.asyncio
async def test_answer_is_told_under_a_published_prefix(prefix: str) -> None:
    inner = _Counter()
    inner.finish.set()
    app = write_replay.WriteReplay(inner)
    await _write(app, b"one")
    assert await _ask(app, b"one", prefix) == (200, b"kept", {"count": 1})
    assert (await _ask(app, b"none", prefix))[:2] == (404, b"none")
    assert len(inner.bodies) == 1
