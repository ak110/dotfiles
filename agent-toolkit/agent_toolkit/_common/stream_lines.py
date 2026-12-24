import asyncio
from collections.abc import AsyncIterator


async def iter_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
    buffer = bytearray()
    while True:
        scan_from = len(buffer)
        chunk = await stream.read(64 * 1024)
        if not chunk:
            if buffer:
                yield bytes(buffer)
            return
        buffer.extend(chunk)
        consumed = 0
        while (newline := buffer.find(b"\n", scan_from)) >= 0:
            yield bytes(buffer[consumed : newline + 1])
            consumed = newline + 1
            scan_from = consumed
        if consumed:
            del buffer[:consumed]
