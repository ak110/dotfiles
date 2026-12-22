# SDKの所有taskと制御リクエストの内部境界を、実CLIの代わりに検証する。

import asyncio
from pathlib import Path
from typing import Any

import anyio
import pytest
from anyio.abc import ByteSendStream
from anyio.streams.text import TextSendStream
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, StreamEvent, SystemMessage
from claude_agent_sdk._internal.query import Query
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from agent_toolkit._agents_server import claude_plugins, claude_runtime, service_rpc
from agent_toolkit._agents_server.service_claude_io import SdkResource
from agent_toolkit._agents_server.service_io import Runtime
from agent_toolkit._agents_server.service_resources import ResourceBroker, sdk_event_codec
from agent_toolkit._agents_server.state import SessionState


@pytest.mark.parametrize("failure", ["before", "after", "missing"])
@pytest.mark.asyncio
async def test_adopted_plugin_reload_recovers_connection_without_reapplying(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    applied = []
    broker = ResourceBroker("G1")

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            pass

        async def reload(self, client: Any) -> dict[str, Any]:
            del client
            applied.append(True)
            self.resource_root = tmp_path / "new"
            self.updated = True
            return {}

    class Raw:
        def __init__(self, _options):
            pass

        async def connect(self, prompt=None):
            assert prompt is None

        async def receive_messages(self):
            while True:
                yield await asyncio.Queue().get()

        async def disconnect(self):
            pass

    failed = False

    async def request(_origin, operation, arguments):
        nonlocal failed
        reload_call = operation == "call" and arguments["arguments"]["name"] == "plugin_reload"
        if reload_call and not failed and failure != "missing":
            failed = True
            if failure == "after":
                await broker.call(**arguments)
            raise OSError("fixture: generation link interruption")
        return await getattr(broker, operation)(**arguments)

    monkeypatch.setattr(service_rpc, "request", request)
    cwd = tmp_path / "work"
    cwd.mkdir()
    options = {"cwd": str(cwd), "plugins": [{"path": str(tmp_path / "old")}]}
    async with Reloader(options, asyncio.get_running_loop()) as reloader:
        first = SdkResource.create(Runtime("G1", {"generation": "G1"}, broker), Raw, None, reloader=reloader)
        await first.connect()
        reloader.request_reload()
        descriptor = await first.detach()
        assert await broker.transfer(descriptor["identifier"], "G1", "G2")
        target = SdkResource.attach(Runtime("G2", {"generation": "G2"}, ResourceBroker("G2")), descriptor)
        try:
            await target.read_plugin_state()
            session = SessionState("s", str(tmp_path), engine="claude")
            session.cli_turn_state = "idle"
            session.result_delivered = True
            if failure == "missing":
                cwd.rmdir()
            await target.reload_if_idle(target, session)
            assert target.plugin_path == tmp_path / "old"
            assert len(applied) == int(failure == "after")
            if failure == "missing":
                assert reloader.pending
                cwd.mkdir()
            await target.reload_if_idle(target, session)
            assert target.plugin_path == tmp_path / "new" and target.updated
            assert applied == [True]
        finally:
            await target.disconnect()
    assert not broker._resources


@pytest.mark.asyncio
async def test_child_completion_write_outcome_stays_with_shared_sdk_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = ResourceBroker("G1")
    writes: list[str] = []
    owner: asyncio.Task[Any] | None = None
    options = ClaudeAgentOptions(cli_path="synthetic-cli")
    transport = SubprocessCLITransport(prompt="synthetic", options=options)

    class Stdin(ByteSendStream):
        async def send(self, item: bytes) -> None:
            assert asyncio.current_task() is owner
            data = item.decode()
            writes.append(data)
            if "ambiguous" in data:
                raise OSError("合成の書込み異常")

        async def aclose(self) -> None:
            pass

    class Raw(ClaudeSDKClient):
        async def connect(self, prompt=None) -> None:
            nonlocal owner
            owner = asyncio.current_task()
            self._transport = transport
            self._query = Query(transport, is_streaming_mode=True)
            transport._stdin_stream = TextSendStream(Stdin())

    async def request(_origin, name, params):
        return await getattr(broker, name)(**params)

    monkeypatch.setattr(service_rpc, "request", request)
    first = SdkResource.create(Runtime("G1", {"generation": "G1"}, broker), Raw, options)
    await first.connect()
    descriptor = await first.detach()
    assert await first.resource.operation("transfer", expected_owner="G1", new_owner="G2")
    client = SdkResource.attach(Runtime("G2", {"generation": "G2"}, ResourceBroker("G2")), descriptor)
    try:
        outcome, cause = await client.query_child_completion("not sent")
        assert outcome == "not_sent" and cause and "CLIConnectionError" in cause
        assert not writes
        transport._ready = True
        assert await client.query_child_completion("success") == ("sent", None)
        outcome, cause = await client.query_child_completion("ambiguous")
        assert outcome == "unconfirmed" and cause and "CLIConnectionError" in cause
        assert len(writes) == 2
        assert "success" in writes[0] and "ambiguous" in writes[1]
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_terminal_event_does_not_strand_released_resource(failure):
    """正常EOFと受信失敗の後にも、保存・ACKを終えて元世代を退出可能にする。"""
    broker = ResourceBroker("G1")
    saved = []

    async def save():
        saved.append(True)

    class Raw:
        def __init__(self, _options):
            pass

        async def connect(self, prompt=None):
            del prompt

        async def receive_messages(self):
            if failure:
                raise RuntimeError("connection failed")
            messages: tuple[SystemMessage, ...] = ()
            for message in messages:
                yield message

        async def disconnect(self):
            pass

    client = SdkResource.create(Runtime("G1", {"generation": "G1"}, broker, save), Raw, None)
    await client.connect()
    if failure:
        with pytest.raises(RuntimeError, match="connection failed"):
            await anext(client.receive_messages())
    else:
        assert [message async for message in client.receive_messages()] == []
    await client.disconnect()
    assert saved == [True]
    assert not broker._resources


@pytest.mark.asyncio
async def test_text_deltas_do_not_trigger_saving_and_acknowledging() -> None:
    """1ターンのイベントの9割を占める文字列の差分で、状態の保存と応答確認を動かさない。  pyfltr: allow-comment"""
    broker = ResourceBroker("G1")
    saved = []

    async def save() -> None:
        saved.append(True)

    class Raw:
        def __init__(self, _options):
            pass

        async def connect(self, prompt=None):
            del prompt

        async def receive_messages(self):
            kinds = ["message_start", "content_block_start", *["content_block_delta"] * 50, "content_block_stop"]
            for kind in [*kinds, "message_delta", "message_stop"]:
                yield StreamEvent(uuid="event", session_id="s", event={"type": kind})

        async def disconnect(self):
            pass

    client = SdkResource.create(Runtime("G1", {"generation": "G1"}, broker, save), Raw, None)
    await client.connect()
    received = [message.event["type"] async for message in client.receive_messages()]
    await client.disconnect()
    assert received == ["message_start", "message_stop"]
    # 終端の通知の保存を含む。  pyfltr: allow-comment
    assert len(saved) == broker.emitted_events == 3


@pytest.mark.asyncio
async def test_three_generations_keep_unacknowledged_event(monkeypatch):
    broker = ResourceBroker("G1")
    calls = []
    messages: asyncio.Queue[SystemMessage] = asyncio.Queue()

    class Raw:
        def __init__(self, _options):
            self.owner = None

        async def connect(self, prompt=None):
            del prompt
            self.owner = asyncio.current_task()
            calls.append("connect")

        async def query(self, prompt, session_id):
            del session_id
            calls.append(prompt)

        async def receive_messages(self):
            while True:
                yield await messages.get()

        async def disconnect(self):
            assert asyncio.current_task() is self.owner
            calls.append("disconnect")

    async def request(_origin, name, params):
        return await getattr(broker, name)(**params)

    monkeypatch.setattr(service_rpc, "request", request)
    first = SdkResource.create(Runtime("G1", {"generation": "G1"}, broker), Raw, None)
    await first.connect()
    await messages.put(SystemMessage(subtype="init", data={"all": [1, 2]}))
    stream = first.receive_messages()
    message = await anext(stream)
    assert message.data == {"all": [1, 2]}
    await stream.aclose()
    for old, generation in ((first, "G2"),):
        descriptor = await old.detach()
        assert descriptor["sequence"] == 0
        assert await old.resource.operation("transfer", expected_owner="G1", new_owner=generation)
        second = SdkResource.attach(Runtime(generation, {"generation": generation}, broker), descriptor)
    with pytest.raises(PermissionError):
        await first.disconnect()
    descriptor = await second.detach()
    assert await second.resource.operation("transfer", expected_owner="G2", new_owner="G3")
    third = SdkResource.attach(Runtime("G3", {"generation": "G3"}, broker), descriptor)
    assert descriptor["origin"]["generation"] == "G1"
    replay = third.receive_messages()
    assert await anext(replay) == message
    await third.query("next")
    await third.disconnect()
    await replay.aclose()
    await stream.aclose()
    assert calls == ["connect", "next", "disconnect"]


@pytest.mark.asyncio
async def test_pause_does_not_interrupt_save_and_detach_waits():
    broker = ResourceBroker("G1")
    entered, finish = asyncio.Event(), asyncio.Event()

    async def save():
        entered.set()
        await finish.wait()

    async def close():
        pass

    identifier = broker.register({"close": close})
    await broker.emit(identifier, {"message": sdk_event_codec().encode(SystemMessage(subtype="init", data={}))})
    runtime = Runtime("G1", {"generation": "G1"}, broker, save)
    client = SdkResource.attach(runtime, {"identifier": identifier, "origin": runtime.target, "sequence": 0})
    stream = client.receive_messages()
    await anext(stream)
    finishing = asyncio.create_task(client.finish_message())
    await entered.wait()
    client.pause()
    assert client.transferred
    detach = asyncio.create_task(client.detach())
    await asyncio.sleep(0)
    assert not detach.done()
    finish.set()
    assert (await detach)["sequence"] == 1
    await finishing
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    await client.disconnect()


@pytest.mark.parametrize("session_id", ["s1", None])
@pytest.mark.asyncio
async def test_finish_message_saves_only_the_receiving_session(session_id):
    """取り込んだsessionが分かればそのsessionだけを保存して確認応答し、無ければ全体を保存する。  pyfltr: allow-comment"""
    broker = ResourceBroker("G1")
    saves = []

    async def save():
        saves.append("all")

    async def save_sessions(identifiers):
        saves.append(identifiers)

    async def close():
        pass

    identifier = broker.register({"close": close})
    await broker.emit(identifier, {"message": sdk_event_codec().encode(SystemMessage(subtype="init", data={}))})
    runtime = Runtime("G1", {"generation": "G1"}, broker, save, save_sessions=save_sessions)
    client = SdkResource.attach(runtime, {"identifier": identifier, "origin": runtime.target, "sequence": 0})
    stream = client.receive_messages()
    await anext(stream)
    await client.finish_message(session_id)
    assert saves == ([{"s1"}] if session_id else ["all"])
    assert (await client.detach())["sequence"] == 1
    await stream.aclose()
    await client.disconnect()


@pytest.mark.asyncio
async def test_owner_cancel_scope_cleanup_retry_and_cancelled_operations():
    broker = ResourceBroker("G1")
    sent, finish = asyncio.Event(), asyncio.Event()
    calls = []
    cleanup_calls = 0

    class Raw:
        def __init__(self, options):
            assert options == "options"
            self._query = self
            self.scope = None

        async def connect(self, prompt):
            assert prompt is None
            self.scope = anyio.CancelScope()
            # SDKと同じく、connectとdisconnectをまたいで同じtaskにcancel scopeを保持する。
            self.scope.__enter__()
            calls.append("connect")

        async def query(self, prompt, session_id):
            del session_id
            sent.set()
            await finish.wait()
            calls.append(prompt)

        async def receive_messages(self):
            await asyncio.Event().wait()
            yield

        async def disconnect(self):
            assert self.scope is not None
            self.scope.__exit__(None, None, None)
            calls.append("disconnect")

    async def cleanup():
        nonlocal cleanup_calls
        cleanup_calls += 1
        if cleanup_calls == 1:
            raise OSError("cleanup")

    client = SdkResource.create(Runtime("G1", {"generation": "G1"}, broker), Raw, "options", cleanup)
    await client.connect()
    reading = asyncio.create_task(anext(client.receive_messages()))
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    query = asyncio.create_task(client.query("body"))
    await sent.wait()
    query.cancel()
    with pytest.raises(asyncio.CancelledError):
        await query
    finish.set()
    with pytest.raises(ValueError):
        await client._call("__getattribute__")
    with pytest.raises(OSError, match="cleanup"):
        await client.disconnect()
    await client.disconnect()
    assert cleanup_calls == 2
    assert calls == ["connect", "body", "disconnect"]


@pytest.mark.asyncio
async def test_connect_failure_can_be_released():
    calls = []

    class Raw:
        def __init__(self, options):
            pass

        async def connect(self, prompt):
            raise OSError("connect")

        async def disconnect(self):
            calls.append("disconnect")

    broker = ResourceBroker("G1")
    client = SdkResource.create(Runtime("G1", {"generation": "G1"}, broker), Raw, None)
    with pytest.raises(OSError, match="connect"):
        await client.connect()
    await client.disconnect()
    assert calls == ["disconnect"]


@pytest.mark.asyncio
async def test_disconnect_discards_unread_events():
    broker = ResourceBroker("G1")

    async def close():
        pass

    identifier = broker.register({"close": close})
    await broker.emit(identifier, {"message": sdk_event_codec().encode(SystemMessage(subtype="init", data={}))})
    runtime = Runtime("G1", {"generation": "G1"}, broker)
    client = SdkResource.attach(runtime, {"identifier": identifier, "origin": runtime.target, "sequence": 0})

    await client.disconnect()

    assert identifier not in broker._resources


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [True, False])
async def test_disconnect_wait_timeout_still_removes_resource_from_origin(monkeypatch: pytest.MonkeyPatch, remote: bool):
    """切断の待ちを打ち切っても、元世代のbrokerから資源が消え、元世代が終了を妨げられない。  pyfltr: allow-comment

    2026-12-07のeuryaleで、Claude CLIの停止が切断の待ち時間を超え、元世代に解放済みの資源が
    未確認のイベントとともに残り、受付先でない旧世代が1日以上終わらなかった。
    """
    origin = ResourceBroker("G1")
    stopping = asyncio.Event()
    stopped = asyncio.Event()

    async def close():
        stopping.set()
        await stopped.wait()

    identifier = origin.register({"close": close})
    await origin.emit(identifier, {"message": sdk_event_codec().encode(SystemMessage(subtype="init", data={}))})
    if remote:
        assert await origin.transfer(identifier, "G1", "G2")
        runtime = Runtime("G2", {"generation": "G2"}, ResourceBroker("G2"))

        async def request(_origin, name, params):
            # pyfltr: allow-comment 元世代は要求側が接続を閉じても、受け付けた操作を最後まで進める。
            return await asyncio.shield(asyncio.create_task(getattr(origin, name)(**params)))

        monkeypatch.setattr(service_rpc, "request", request)
        client = SdkResource.attach(runtime, {"identifier": identifier, "origin": {"generation": "G1"}, "sequence": 0})
    else:
        runtime = Runtime("G1", {"generation": "G1"}, origin)
        client = SdkResource.attach(runtime, {"identifier": identifier, "origin": runtime.target, "sequence": 0})
    monkeypatch.setattr(claude_runtime, "_DISCONNECT_TIMEOUT", 0.05)
    backend = object.__new__(claude_runtime.ClaudeRuntime)
    backend._disconnects = set()

    await backend._disconnect_client(client)
    assert stopping.is_set()
    assert identifier in origin._resources

    stopped.set()
    while identifier in origin._resources:
        await asyncio.sleep(0.01)
