import asyncio

import pytest

from agent_toolkit._agents_server import runtime_version, service, service_rpc
from agent_toolkit._agents_server.service_generations import GenerationRegistry


@pytest.mark.asyncio
@pytest.mark.windows
@pytest.mark.parametrize("version", ["1.2.3", "1.2.3.4"])
async def test_agents_version_comes_from_live_accepting_generation(tmp_path, monkeypatch, version):
    directory = tmp_path / "services" / "agents-server"
    monkeypatch.setattr(runtime_version.service_distribution, "normal_namespace", lambda _caller: directory)
    registry = GenerationRegistry(directory)
    generation = "a" * 64
    registry.reserve(generation, tmp_path, version)
    stop = asyncio.Event()
    server = asyncio.create_task(service.run(directory, generation, stop=stop))
    try:
        async with asyncio.timeout(10):
            while not (directory / f"{generation}.json").is_file():
                if server.done():
                    await server
                    pytest.fail("受付世代が起動前に終了した")
                await asyncio.sleep(0.01)
        target = service_rpc.discovery(directory, generation)
        assert (await asyncio.to_thread(runtime_version.observe))[1] is None
        await asyncio.to_thread(service_rpc.request_sync, target, "publish", {}, timeout=5)
        assert await asyncio.to_thread(runtime_version.observe) == (True, f"{version}/{generation}")
    finally:
        stop.set()
        await asyncio.wait_for(server, timeout=10)
    assert runtime_version.observe()[1] is None


def test_version_observation_selects_normal_namespace_separately(tmp_path, monkeypatch):
    shared = tmp_path / "agents-server"
    isolated = tmp_path / "agents-server-isolated-test"
    observed = []
    monkeypatch.setattr(runtime_version.service_distribution, "normal_namespace", lambda _caller: shared)
    monkeypatch.setattr(runtime_version.service_transport, "namespace", lambda _caller: isolated)
    monkeypatch.setattr(runtime_version.service_transport, "plugin_caller", lambda caller, _root: caller)

    def read(directory):
        observed.append(directory)
        return True, {shared: "1.2.3", isolated: "1.2.2"}[directory]

    monkeypatch.setattr(runtime_version, "_observe", read)
    assert runtime_version.observe() == (True, "1.2.3")
    assert runtime_version.observe_isolated() == (isolated.name, "1.2.2")
    assert observed == [shared, isolated]


def test_generation_whose_process_ended_is_observed_as_stopped(tmp_path, monkeypatch):
    directory = tmp_path / "agents-server"
    registry = GenerationRegistry(directory)
    generation = "a" * 64
    registry.reserve(generation, tmp_path, "1.2.3")
    monkeypatch.setattr(runtime_version.service_distribution, "normal_namespace", lambda _caller: directory)
    assert runtime_version.observe() == (False, None)
    current = {"generation": generation, "version": "1.2.3", "ready": True, "process": "999999999:1"}
    monkeypatch.setattr(GenerationRegistry, "current", lambda _self: current)
    assert runtime_version.observe() == (False, None)
