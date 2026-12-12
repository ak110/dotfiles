from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import os
import pathlib
import types
from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import service, service_io, service_transport
from agent_toolkit._agents_server.codex_protocol import AppServerError, RequestNotSentError, TurnStartNotSentError
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._agents_server.session_errors import DelegateBackendError
from agent_toolkit._common import codex_fast_mode, process_tree, runtime_environment
from agent_toolkit._common.atomic_file import atomic_write

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


class _RawCodex:
    def __init__(
        self,
        notification: Callable[[dict], Awaitable[None]],
        server_request: Callable[[dict], Awaitable[None]],
        failure: Callable[[BaseException], Awaitable[None]],
    ) -> None:
        self.process = types.SimpleNamespace(pid=os.getpid())
        self.parent_environment: dict[str, str] = {}
        self.closed = 0
        self.force_closed = False
        self.residual: list[str] = []
        self.calls: list[str] = []
        self.notification = notification
        self.server_request = server_request
        self.failure = failure

    async def start(self) -> None:
        pass

    async def request(self, method: str, _params: dict | None, *, on_sent_async: Callable[[], Awaitable[None]]) -> dict:
        self.calls.append(method)
        await on_sent_async()
        return {"method": method}

    async def send(self, _message: dict) -> None:
        pass

    async def notify(self, _method: str, _params: dict | None) -> None:
        pass

    async def close(self) -> list[str]:
        self.closed += 1
        self.force_closed = process_tree.FORCE_STOP.get()
        return list(self.residual)


@pytest.mark.asyncio
async def test_origin_resource_survives_three_owners_without_old_decoder(tmp_path: pathlib.Path) -> None:
    caller = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    directory = service_transport.namespace(caller)
    broker = ResourceBroker("G1")
    stop = asyncio.Event()
    serving = asyncio.create_task(service.run(directory, "G1", stop=stop, resources=broker))
    raw: _RawCodex | None = None
    clients: list[service_io.CodexResource] = []
    values: list[tuple[str, str]] = []
    saved: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
    destination = tmp_path / "result.json"

    async def unexpected(_value: Any) -> None:
        pytest.fail("未発生のイベントを受信した")

    def controller(generation: str, target: dict) -> tuple[service_io.Runtime, Callable[[dict], Awaitable[None]]]:
        async def notification(message: dict) -> None:
            values.append((generation, message["value"]))

        async def save() -> None:
            await asyncio.to_thread(atomic_write, destination, json.dumps(values))
            if values:
                saved.put_nowait(values[-1])

        runtime = service_io.Runtime(generation, target, broker if generation == "G1" else ResourceBroker(generation), save)
        return runtime, notification

    try:
        async with asyncio.timeout(10):
            ready = directory / "G1.json"
            while not ready.exists():
                if serving.done():
                    await serving
                await asyncio.sleep(0)
            origin = json.loads(ready.read_text(encoding="utf-8"))
            broker.owner_identity = origin["server_instance"]
            runtime, handler = controller("G1", origin)

            def factory(*args: Any) -> _RawCodex:
                nonlocal raw
                raw = _RawCodex(*args)
                return raw

            client = service_io.CodexResource.create(runtime, factory, handler, unexpected, unexpected)
            clients.append(client)
            await client.start()
            assert raw is not None
            sent: list[bool] = []
            assert await client.request("thread/read", {}, on_sent=lambda: sent.append(True)) == {"method": "thread/read"}
            assert sent == [True]
            for number, generation in enumerate(("G1", "G2", "G3"), 1):
                await raw.notification({"value": str(number)})
                while await saved.get() != (generation, str(number)):
                    pass
                assert json.loads(destination.read_text(encoding="utf-8")) == [list(value) for value in values]
                if generation == "G3":
                    break
                descriptor = await client.detach()
                assert descriptor["origin"]["generation"] == "G1"
                next_generation = f"G{number + 1}"
                assert await client.resource.operation(
                    "transfer",
                    expected_owner=client.resource.runtime.owner,
                    new_owner=next_generation,
                )

                runtime, handler = controller(next_generation, {"generation": next_generation})
                client = service_io.CodexResource.attach(runtime, descriptor, handler, unexpected, unexpected)
                clients.append(client)
            assert values == [("G1", "1"), ("G2", "2"), ("G3", "3")]
            assert raw.calls == ["thread/read"]
            assert (raw.closed, tuple(raw.calls)) == (0, ("thread/read",))
            with pytest.raises(PermissionError):
                await clients[0].close()
            with pytest.raises(RuntimeError, match="PermissionError"):
                await clients[1].close()
            assert (raw.closed, tuple(raw.calls)) == (0, ("thread/read",))
            with process_tree.FORCE_STOP.set(True):
                assert not await clients[2].close()
            assert raw.force_closed
            assert raw.closed == 1
    finally:
        for client in clients:
            await client.detach()
        stop.set()
        await asyncio.wait_for(serving, 10)


@pytest.mark.parametrize("residual", [[], ["pid=7: codex app-server"]])
@pytest.mark.asyncio
async def test_consumer_failure_is_reported_as_reader_failure(tmp_path: pathlib.Path, residual: list[str]) -> None:
    caller = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    directory = service_transport.namespace(caller)
    broker = ResourceBroker("G1")
    stop = asyncio.Event()
    serving = asyncio.create_task(service.run(directory, "G1", stop=stop, resources=broker))
    raw: _RawCodex | None = None
    client: service_io.CodexResource | None = None
    failures: asyncio.Queue[tuple[BaseException, int]] = asyncio.Queue()

    async def save() -> None:
        raise RuntimeError("保存の失敗")

    async def notification(_message: dict) -> None:
        pass

    async def unexpected(_value: Any) -> None:
        pytest.fail("未発生のイベントを受信した")

    async def failure(error: BaseException) -> None:
        assert raw is not None
        failures.put_nowait((error, raw.closed))

    def factory(*args: Any) -> _RawCodex:
        nonlocal raw
        raw = _RawCodex(*args)
        raw.residual = residual
        return raw

    try:
        async with asyncio.timeout(10):
            ready = directory / "G1.json"
            while not ready.exists():
                if serving.done():
                    await serving
                await asyncio.sleep(0)
            origin = json.loads(ready.read_text(encoding="utf-8"))
            broker.owner_identity = origin["server_instance"]
            runtime = service_io.Runtime("G1", origin, broker, save)
            client = service_io.CodexResource.create(runtime, factory, notification, unexpected, failure)
            await client.start()
            assert raw is not None
            await raw.notification({"value": "1"})
            error, closed = await failures.get()
            assert closed == 1
            assert isinstance(error, AppServerError)
            assert "保存の失敗" in str(error)
            assert all(item in str(error) for item in residual)
            assert client.reader_failure is error
    finally:
        if client is not None:
            await client.detach()
        stop.set()
        await asyncio.wait_for(serving, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("app_server_alive", [False, True])
async def test_close_after_owner_generation_exited(monkeypatch, app_server_alive):
    """資源を所有した世代が先に終了しても終了処理を失敗させず、App Serverが残る場合だけ所有を保つ。

    2026-11-17、移譲途中の資源の停止で現行世代の終了処理が失敗した。
    """

    class _Gone:
        origin = {"generation": "G1", "process": "999999:gone"}

        async def operation(self, *_args, **_kwargs):
            raise ConnectionRefusedError("所有世代は終了済み")

    async def unexpected(*_args):
        raise AssertionError("呼ばれない")

    client = service_io.CodexResource(cast(Any, _Gone()), unexpected, unexpected, unexpected)
    client.process = types.SimpleNamespace(pid=4242)
    monkeypatch.setattr(service_io.psutil, "pid_exists", lambda pid: app_server_alive and pid == 4242)

    residual = await client.close()

    assert bool(residual) is app_server_alive
    if app_server_alive:
        assert "pid=4242" in residual[0] and "G1" in residual[0]


@pytest.mark.asyncio
async def test_close_stops_consumer_before_releasing_broker_resource() -> None:
    waiting = asyncio.Event()
    reads: list[str] = []
    failures: list[BaseException] = []

    class _DelayedReply(ResourceBroker):
        async def events(self, resource_id: str, owner_generation: str, after_sequence: int, wait: float = 0) -> list[dict]:
            reads.append(resource_id)
            waiting.set()
            return await super().events(resource_id, owner_generation, after_sequence, wait)

        async def release(self, resource_id: str, owner_generation: str) -> None:
            await super().release(resource_id, owner_generation)
            # 別世代へ解放結果が届く前に、待機していた受信側へ実行枠を渡す。  # pyfltr: allow-comment
            await asyncio.sleep(0)

    async def unexpected(_event: Any) -> None:
        pytest.fail("未発生のイベントを受信した")

    async def failed(error: BaseException) -> None:
        failures.append(error)

    broker = _DelayedReply("G1")
    runtime = service_io.Runtime("G1", {"generation": "G1"}, broker)
    client = service_io.CodexResource.create(runtime, _RawCodex, unexpected, unexpected, failed)
    await client.start()
    async with asyncio.timeout(3):
        await waiting.wait()
        assert await client.close() == []
    assert reads == [client.resource.identifier]
    assert not failures
    assert broker.backlog(client.resource.identifier) is None


@pytest.mark.asyncio
async def test_closing_after_reader_stopped_releases_resource_with_unread_events() -> None:
    broker = ResourceBroker("G1")
    runtime = service_io.Runtime("G1", {"generation": "G1", "process": "1:owner"}, broker)
    raw: _RawCodex | None = None
    failures: list[BaseException] = []

    def factory(*args: Any) -> _RawCodex:
        nonlocal raw
        raw = _RawCodex(*args)
        return raw

    async def stop_reading(_message: dict) -> None:
        raise RuntimeError("受信処理の停止")

    async def unexpected(_value: Any) -> None:
        pytest.fail("未発生のイベントを受信した")

    async def failure(error: BaseException) -> None:
        failures.append(error)

    client = service_io.CodexResource.create(runtime, factory, stop_reading, unexpected, failure)
    await client.start()
    assert raw is not None
    async with asyncio.timeout(5):
        for number in range(3):
            await raw.notification({"number": number})
        while not failures:
            await asyncio.sleep(0)
        assert await client.close() == []
    assert raw.closed >= 1
    assert broker.backlog(client.resource.identifier) is None


@pytest.mark.asyncio
async def test_full_notification_queue_does_not_wait_for_sent_callback() -> None:
    broker = ResourceBroker("G1")
    broker._event_limit = 1  # pylint: disable=protected-access
    runtime = service_io.Runtime("G1", {"generation": "G1"}, broker)
    raws: list[_RawCodex] = []

    def factory(*args):
        raw = _RawCodex(*args)
        raws.append(raw)
        return raw

    async def unused(_value):
        raise AssertionError("受信を開始していない")

    client = service_io.CodexResource.create(runtime, factory, unused, unused, unused)
    try:
        await raws[0].notification({"value": 1})
        async with asyncio.timeout(2):
            assert await client.request("thread/read") == {"method": "thread/read"}
            sent = asyncio.Event()
            assert await client.request("account/read", on_sent=sent.set) == {"method": "account/read"}
        assert sent.is_set()
        assert broker.backlog(client.resource.identifier) == (1, 1)
    finally:
        await client.close()


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("mode", ["false", "true", "auto"])
@pytest.mark.asyncio
async def test_retained_resource_delivers_each_request_once_across_broker_versions(tmp_path, monkeypatch, legacy, mode):
    broker = ResourceBroker("old")
    origin = {"generation": "old", "process": "origin"}
    old_runtime = service_io.Runtime("old", origin, broker)
    runtime = service_io.Runtime("new", {"generation": "new", "process": "new"}, ResourceBroker("new"))
    sent: list[tuple[str, str]] = []

    async def ignore(*_args) -> None:
        pass

    async def forward(target, name, arguments):
        assert target == origin
        return await getattr(broker, name)(**json.loads(json.dumps(arguments)))

    monkeypatch.setattr(service_io.service_rpc, "request", forward)
    descriptor: dict[str, Any]
    if legacy:

        async def request(method, params, ticket):
            if method == "turn/start":
                assert ticket is not None
            sent.append((method, params["serviceTier"]))
            return {"result": {}}

        identifier = broker.register({"request": request, "close": ignore})
        descriptor = {"identifier": identifier, "origin": origin, "sequence": 0, "environment": {}, "pid": None}
    else:

        class Raw(_RawCodex):
            async def request(self, method, _params, *, on_sent_async, before_send=None):
                with before_send() if before_send is not None else contextlib.nullcontext():
                    sent.append((method, _params["serviceTier"]))
                await on_sent_async()
                return {}

        original = service_io.CodexResource.create(old_runtime, Raw, ignore, ignore, ignore)
        descriptor = await original.detach()
        identifier = descriptor["identifier"]
    assert await broker.transfer(identifier, old_runtime.owner, runtime.owner)
    client = service_io.CodexResource.attach(runtime, descriptor, ignore, ignore, ignore)
    now = datetime.datetime.now(datetime.UTC)
    tier = "default" if mode == "false" else "priority"
    decision = codex_fast_mode.FastTier(tier, mode, observed_at=now if mode == "auto" else None)
    expected = "default" if legacy and mode == "auto" else tier
    observed: list[str] = []
    outgoing = codex_fast_mode.outgoing_metadata("openai", decision, record_start=False)
    try:
        await client.request("thread/resume", {}, outgoing_speed=outgoing)
        params: dict[str, Any] = {}
        await client.request(
            "turn/start", params, outgoing_speed=outgoing, on_sent=lambda: observed.append(params["serviceTier"])
        )
        assert sent == [("thread/resume", expected), ("turn/start", expected)]
        assert observed == [expected]
    finally:
        if legacy:
            await client.detach()
            await broker.release(identifier, runtime.owner)
            await broker.discard(identifier, runtime.owner)
        else:
            assert await client.close() == []


@pytest.mark.asyncio
async def test_quota_only_event_batch_is_acknowledged_without_control_save() -> None:
    calls = []

    async def save():
        calls.append("save")

    async def notification(message):
        calls.append(message["method"])

    async def other(_message):
        pytest.fail("通知以外のイベントを受信した")

    methods = [
        ["account/updated", "account/rateLimits/updated"],
        ["thread/closed"],
        ["item/started", "account/rateLimits/updated"],
    ]
    sequence = 0

    async def operation(name, **arguments):
        nonlocal sequence
        if name == "acknowledge":
            calls.append(arguments["sequence"])
            return None
        assert name == "events"
        if not methods:
            client._closed = True  # pylint: disable=protected-access
            return []
        events = []
        for method in methods.pop(0):
            sequence += 1
            events.append({"sequence": sequence, "payload": {"kind": "notification", "value": {"method": method}}})
        return events

    resource = types.SimpleNamespace(runtime=types.SimpleNamespace(save=save), operation=operation)
    client = service_io.CodexResource(cast(service_io.Resource, resource), notification, other, other)
    await client._consume_events()  # pylint: disable=protected-access
    assert calls == [
        "account/updated",
        "account/rateLimits/updated",
        2,
        "thread/closed",
        3,
        "item/started",
        "account/rateLimits/updated",
        "save",
        5,
    ]


@pytest.mark.asyncio
async def test_event_batch_saves_union_of_affected_sessions_before_ack() -> None:
    calls = []
    events = [
        {"sequence": index, "payload": {"kind": "notification", "value": {"ids": ids}}}
        for index, ids in enumerate((["first"], [], ["second", "first"]), 1)
    ]

    async def save():
        pytest.fail("無関係なセッションを保存した")

    async def save_sessions(identifiers):
        calls.append(identifiers)

    async def notification(message):
        return set(message["ids"])

    async def unexpected(_message):
        pytest.fail("通知以外のイベントを受信した")

    async def operation(name, **arguments):
        if name == "acknowledge":
            calls.append(arguments["sequence"])
            return None
        if arguments["after_sequence"]:
            client._closed = True  # pylint: disable=protected-access
            return []
        return events

    runtime = service_io.Runtime("test", {}, ResourceBroker("test"), save, save_sessions=save_sessions)
    resource = types.SimpleNamespace(runtime=runtime, operation=operation)
    client = service_io.CodexResource(cast(service_io.Resource, resource), notification, unexpected, unexpected)
    await client._consume_events()  # pylint: disable=protected-access
    assert calls == [{"first", "second"}, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "expected"), [("thread/resume", RequestNotSentError), ("turn/start", TurnStartNotSentError)]
)
async def test_pre_send_failure_keeps_its_type_through_the_service_resource(monkeypatch, method, expected) -> None:
    """App Serverへ書き込む前の失敗は、別の世代の管理サービスの資源を経ても送出前の失敗として届く。  pyfltr: allow-comment"""
    broker = ResourceBroker("old")
    origin = {"generation": "old", "process": "origin"}
    old_runtime = service_io.Runtime("old", origin, broker)
    runtime = service_io.Runtime("new", {"generation": "new", "process": "new"}, ResourceBroker("new"))

    async def ignore(*_args) -> None:
        pass

    async def forward(target, name, arguments):
        # 管理サービスの間の呼び出しは例外の型を運ばず、本文だけを`DelegateBackendError`で返す。  pyfltr: allow-comment
        assert target == origin
        try:
            return await getattr(broker, name)(**json.loads(json.dumps(arguments)))
        except AppServerError as error:
            raise DelegateBackendError(str(error)) from None

    class Raw(_RawCodex):
        async def request(self, method, _params, *, on_sent_async, before_send=None):
            del on_sent_async, before_send
            self.calls.append(method)
            error_type = TurnStartNotSentError if method == "turn/start" else RequestNotSentError
            raise error_type("Codex App Server is not running")

    monkeypatch.setattr(service_io.service_rpc, "request", forward)
    original = service_io.CodexResource.create(old_runtime, Raw, ignore, ignore, ignore)
    descriptor = await original.detach()
    assert await broker.transfer(descriptor["identifier"], old_runtime.owner, runtime.owner)
    client = service_io.CodexResource.attach(runtime, descriptor, ignore, ignore, ignore)
    try:
        with pytest.raises(expected):
            await client.request(method, {}, on_sent=lambda: pytest.fail("送出していない要求を送出済みとした"))
    finally:
        assert await client.close() == []
