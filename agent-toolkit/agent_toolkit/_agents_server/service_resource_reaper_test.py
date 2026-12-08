from __future__ import annotations

import json
import os
import subprocess
import sys

import psutil
import pytest

from agent_toolkit._agents_server import service_resource_reaper
from agent_toolkit._agents_server.service_resource_reaper import SWEEP_SECONDS, ResourceReaper
from agent_toolkit._agents_server.service_resources import ResourceBroker


def _broker(closed: list[str]) -> tuple[ResourceBroker, str]:
    broker = ResourceBroker("old", owner_identity="old-instance")
    identifier = ""

    async def close() -> None:
        closed.append(identifier)

    identifier = broker.register({"close": close})
    return broker, identifier


async def _sweep_twice(reaper: ResourceReaper) -> list[str]:
    await reaper.sweep(0.0)
    return await reaper.sweep(SWEEP_SECONDS)


@pytest.mark.asyncio
async def test_unreferenced_local_resource_is_closed_on_second_observation():
    closed: list[str] = []
    broker, identifier = _broker(closed)
    reaper = ResourceReaper(broker, "old-instance", dict, lambda _identifier: False)
    assert await reaper.sweep(0.0) == []
    assert not closed
    assert await reaper.sweep(SWEEP_SECONDS / 2) == []
    assert await reaper.sweep(SWEEP_SECONDS) == [identifier]
    assert closed == [identifier]
    assert not broker._resources  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_resource_referenced_in_either_observation_is_kept():
    closed: list[str] = []
    broker, _identifier = _broker(closed)
    answers = iter([False, True, False])
    reaper = ResourceReaper(broker, "old-instance", dict, lambda _identifier: next(answers))
    await reaper.sweep(0.0)
    await reaper.sweep(SWEEP_SECONDS)
    assert await reaper.sweep(2 * SWEEP_SECONDS) == []
    assert not closed


@pytest.mark.asyncio
async def test_resource_of_exited_owner_generation_is_closed(monkeypatch):
    closed: list[str] = []
    broker, identifier = _broker(closed)
    owner = "new-instance"
    broker._resources[identifier]["owner"] = owner  # pylint: disable=protected-access
    entries = {"new": {"server_instance": owner, "process": "1:2"}}
    monkeypatch.setattr(service_resource_reaper.agents_generation_index, "generation_process_liveness", lambda _value: False)
    reaper = ResourceReaper(broker, "old-instance", lambda: entries, lambda _identifier: True)
    assert await _sweep_twice(reaper) == [identifier]
    assert closed == [identifier]


@pytest.mark.parametrize("answer", [True, None, "error"])
@pytest.mark.asyncio
async def test_resource_of_live_owner_is_kept_unless_owner_denies_it(monkeypatch, answer):
    closed: list[str] = []
    broker, identifier = _broker(closed)
    owner = "new-instance"
    broker._resources[identifier]["owner"] = owner  # pylint: disable=protected-access
    entries = {"new": {"server_instance": owner, "process": "1:2", "endpoint": "x"}}
    queried: list[tuple[str, dict]] = []

    async def request(_target, operation, arguments, **_kwargs):
        queried.append((operation, arguments))
        if answer == "error":
            raise OSError("接続できない")
        return answer

    monkeypatch.setattr(service_resource_reaper.agents_generation_index, "generation_process_liveness", lambda _value: True)
    monkeypatch.setattr(service_resource_reaper.service_rpc, "request", request)
    reaper = ResourceReaper(broker, "old-instance", lambda: entries, lambda _identifier: False)
    assert await _sweep_twice(reaper) == []
    assert not closed
    assert queried[0] == ("resource_held", {"resource_id": identifier})


@pytest.mark.asyncio
async def test_resource_denied_twice_by_live_owner_is_closed(monkeypatch):
    closed: list[str] = []
    broker, identifier = _broker(closed)
    owner = "new-instance"
    broker._resources[identifier]["owner"] = owner  # pylint: disable=protected-access
    entries = {"new": {"server_instance": owner, "process": "1:2", "endpoint": "x"}}

    async def request(*_args, **_kwargs):
        return False

    monkeypatch.setattr(service_resource_reaper.agents_generation_index, "generation_process_liveness", lambda _value: True)
    monkeypatch.setattr(service_resource_reaper.service_rpc, "request", request)
    reaper = ResourceReaper(broker, "old-instance", lambda: entries, lambda _identifier: True)
    assert await _sweep_twice(reaper) == [identifier]


@pytest.mark.asyncio
async def test_unknown_owner_and_owner_change_between_observations_keep_resource(monkeypatch):
    closed: list[str] = []
    broker, identifier = _broker(closed)
    reaper = ResourceReaper(broker, "old-instance", dict, lambda _identifier: False)
    await reaper.sweep(0.0)
    broker._resources[identifier]["owner"] = "unknown-instance"  # pylint: disable=protected-access
    monkeypatch.setattr(service_resource_reaper.agents_generation_index, "generation_process_liveness", lambda _value: False)
    assert await reaper.sweep(SWEEP_SECONDS) == []
    assert await reaper.sweep(2 * SWEEP_SECONDS) == []
    assert not closed


@pytest.mark.asyncio
async def test_released_resource_with_unread_events_is_discarded():
    closed: list[str] = []
    broker, identifier = _broker(closed)
    await broker.emit(identifier, {"kind": "late"})
    await broker.release(identifier, "old-instance")
    assert identifier in broker._resources  # pylint: disable=protected-access
    reaper = ResourceReaper(broker, "old-instance", dict, lambda _identifier: False)
    assert await _sweep_twice(reaper) == [identifier]
    assert not broker._resources  # pylint: disable=protected-access


def _write_started(directory, instance_id: str, pid: int, create_time: float) -> None:
    started = {"at": "x", "event": "started", "writer": "server", "pid": pid, "create_time": create_time}
    (directory / f"{instance_id}.jsonl").write_text(json.dumps(started) + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_resource_of_owner_replaced_by_restart_of_same_generation_is_closed(tmp_path):
    closed: list[str] = []
    broker, identifier = _broker(closed)
    owner = "gone-instance"
    broker._resources[identifier]["owner"] = owner  # pylint: disable=protected-access
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as exited:
        create_time = psutil.Process(exited.pid).create_time()
        exited.kill()
    _write_started(tmp_path, owner, exited.pid, create_time)
    entries = {"new": {"server_instance": "restarted-instance", "process": "1:2"}}
    reaper = ResourceReaper(broker, "old-instance", lambda: entries, lambda _identifier: True, tmp_path)
    assert await _sweep_twice(reaper) == [identifier]
    assert closed == [identifier]


@pytest.mark.asyncio
async def test_resource_of_unindexed_owner_is_kept_while_alive_or_unknown(tmp_path):
    closed: list[str] = []
    broker, identifier = _broker(closed)
    broker._resources[identifier]["owner"] = "alive-instance"  # pylint: disable=protected-access
    _write_started(tmp_path, "alive-instance", os.getpid(), psutil.Process().create_time())
    reaper = ResourceReaper(broker, "old-instance", dict, lambda _identifier: True, tmp_path)
    assert await _sweep_twice(reaper) == []
    _write_started(tmp_path, "shifted-instance", os.getpid(), psutil.Process().create_time() + 5.0)
    broker._resources[identifier]["owner"] = "shifted-instance"  # pylint: disable=protected-access
    assert await reaper.sweep(2 * SWEEP_SECONDS) == []
    assert await reaper.sweep(3 * SWEEP_SECONDS) == []
    broker._resources[identifier]["owner"] = "unrecorded-instance"  # pylint: disable=protected-access
    assert await reaper.sweep(4 * SWEEP_SECONDS) == []
    assert await reaper.sweep(5 * SWEEP_SECONDS) == []
    assert not closed
