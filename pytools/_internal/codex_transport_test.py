import asyncio
from unittest.mock import Mock

import pytest
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, CloseConnection, Request, TextMessage

from pytools._internal.codex_transport import RpcChannel


@pytest.mark.parametrize("broken_pipe", [False, True])
def test_responses_before_close_in_one_read(broken_pipe: bool) -> None:
    async def receive() -> None:
        reader = asyncio.StreamReader()
        writer = Mock(spec=asyncio.StreamWriter)
        channel = RpcChannel(reader, writer, client=False)
        peer = WSConnection(ConnectionType.CLIENT)
        reader.feed_data(peer.send(Request(host="localhost", target="/", extra_headers=[(b"authorization", b"Bearer test")])))
        await channel.handshake(token="test")
        peer.receive_data(writer.write.call_args.args[0])
        assert isinstance(next(peer.events()), AcceptConnection)
        if broken_pipe:
            writer.drain.side_effect = BrokenPipeError
        reader.feed_data(
            peer.send(TextMessage(data='{"id":1,"result":true}'))
            + peer.send(TextMessage(data='{"id":2,"result":false}'))
            + peer.send(CloseConnection(code=1000))
        )
        assert await channel.receive() == {"id": 1, "result": True}
        assert await channel.receive() == {"id": 2, "result": False}
        with pytest.raises(ConnectionError):
            await channel.send({"id": 2, "result": False})
        with pytest.raises(EOFError):
            await channel.receive()
        peer.receive_data(writer.write.call_args.args[0])
        assert isinstance(next(peer.events()), CloseConnection)

    asyncio.run(receive())


@pytest.mark.asyncio
async def test_close_serializes_with_pending_sends() -> None:
    writer = Mock(spec=asyncio.StreamWriter)
    channel = RpcChannel(asyncio.StreamReader(), writer, client=True)
    channel.codec = Mock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def drain() -> None:
        entered.set()
        await release.wait()

    writer.drain.side_effect = drain
    first = asyncio.create_task(channel.send({"method": "initialize"}))
    await entered.wait()
    second = asyncio.create_task(channel.send({"id": 2, "result": True}))
    closing = asyncio.create_task(channel.stop_sending())
    await asyncio.sleep(0)
    writer.write.assert_called_once()
    writer.close.assert_not_called()
    release.set()
    await first
    with pytest.raises(ConnectionError):
        await second
    await closing
    writer.close.assert_called_once()
