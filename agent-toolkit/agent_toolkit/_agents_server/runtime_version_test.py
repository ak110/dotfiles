import asyncio
import pathlib

import pytest

from agent_toolkit._agents_server import runtime_version, service, service_rpc
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import agents_generation_index
from agent_toolkit._testing import service_ready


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
        target = await service_ready.wait(directory, generation, service_ready.task_ended(server))
        assert (await asyncio.to_thread(runtime_version.observe))[1] is None
        await asyncio.to_thread(service_rpc.request_sync, target, "publish", {}, timeout=5)
        assert await asyncio.to_thread(runtime_version.observe) == (True, f"{version}/{generation}")
    finally:
        stop.set()
        await server
    assert runtime_version.observe()[1] is None


def test_unreadable_generation_record_is_reported(tmp_path, monkeypatch, caplog):
    def denied(_path, **_options):
        raise PermissionError

    monkeypatch.setattr(pathlib.Path, "stat", denied)
    assert runtime_version._observe(tmp_path) == (True, None)
    assert "PermissionError" in caplog.text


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


@pytest.mark.parametrize(("change", "expected"), [("handover_confirmed", "1.2.3/" + "a" * 64), ("process_replaced", None)])
def test_version_survives_handover_record_but_not_process_switch_during_ping(tmp_path, monkeypatch, change, expected):
    """pingの間に受付先の記録が変わっても、同じ起動単位への引継ぎの確定だけなら稼働版を返す。

    pyfltr: allow-comment

    2026-12-05のWindows CI（job 145657362669）で、公開直後の旧世代の退役が引継ぎの確定を書き、
    `atk serve versions`が「稼働バージョン: 取得不能」を返した。
    """
    directory = tmp_path / "agents-server"
    generation = "a" * 64
    with agents_generation_index.locked_index(directory) as data:
        data["generations"][generation] = {
            "generation": generation,
            "epoch": 2,
            "root": str(tmp_path),
            "version": "1.2.3",
            "ready": True,
            "endpoint": "unused",
            "process": "1:1",
            "handover_source": ["old", "2:2"],
        }
        data["current"] = generation
    registry = GenerationRegistry(directory)
    monkeypatch.setattr(runtime_version.service_distribution, "normal_namespace", lambda _caller: directory)
    monkeypatch.setattr(runtime_version.service_transport, "process_alive", lambda _process: True)

    def ping(target, operation, arguments, *, timeout):
        assert (operation, arguments) == ("ping", {})
        if change == "handover_confirmed":
            registry.confirm_handover("old", "2:2")
        else:
            with agents_generation_index.locked_index(directory) as data:
                data["generations"][generation]["process"] = "3:3"
        return {"generation": target["generation"]}

    monkeypatch.setattr(runtime_version.service_rpc, "request_sync", ping)
    assert runtime_version.observe() == (True, expected)
