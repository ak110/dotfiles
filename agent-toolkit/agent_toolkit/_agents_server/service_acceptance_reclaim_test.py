# pylint: disable=protected-access

import argparse
import asyncio
import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import service_context, service_forward, service_rpc, service_transport, tool_commands
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import agents_generation_index, runtime_environment

_RESIDENT = "100:resident"
_DUPLICATE = "200:duplicate"


def _liveness(monkeypatch: pytest.MonkeyPatch, alive: set[str]) -> None:
    monkeypatch.setattr(agents_generation_index, "generation_process_alive", lambda process: process in alive)
    monkeypatch.setattr(service_transport, "process_alive", lambda process: process in alive)


async def _resident(
    directory: pathlib.Path, managers: service_context.ServiceManagers, *, published: bool = True
) -> ServiceCoordinator:
    registry = GenerationRegistry(directory)
    reserved = registry.reserve("same", directory, "1.0.0")
    target: dict[str, Any] = {
        **reserved,
        "process": _RESIDENT,
        "endpoint": "resident-endpoint",
        "server_instance": "resident-instance",
    }
    coordinator = ServiceCoordinator(target, directory, managers, Mock(activate=AsyncMock()), Mock())
    coordinator.record_discovery()
    if published:
        await coordinator.publish()
    return coordinator


def _overwrite_and_exit(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, survives: bool) -> None:
    """同じ世代鍵の起動が常駐を生存と判定できずに受付を上書きし、終了処理で記録を離れる順序。  pyfltr: allow-comment"""
    registry = GenerationRegistry(directory)
    duplicate = {"generation": "same", "process": _DUPLICATE, "endpoint": "duplicate-endpoint"}
    _liveness(monkeypatch, {_DUPLICATE})
    registry.write_ready(duplicate)
    registry.publish("same", endpoint=duplicate["endpoint"], process=_DUPLICATE)
    if survives:
        _liveness(monkeypatch, {_RESIDENT, _DUPLICATE})
        return
    registry.withdraw_idle(duplicate, directory)
    registry.remove_ready("same", _DUPLICATE)
    _liveness(monkeypatch, {_RESIDENT})


@pytest.mark.asyncio
async def test_resident_reclaims_acceptance_after_same_generation_duplicate_exits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-09、同じ版の短命な起動に受付を奪われた常駐が、解除待ちを再開しなかった。  pyfltr: allow-comment"""
    _liveness(monkeypatch, {_RESIDENT})
    coordinator = await _resident(tmp_path, service_context.ServiceManagers(state_root=tmp_path))
    assert await coordinator.tick()

    _overwrite_and_exit(tmp_path, monkeypatch, survives=False)

    assert await coordinator.tick()
    current = GenerationRegistry(tmp_path).current()
    assert current is not None
    assert (current["process"], current["endpoint"], current["ready"]) == (_RESIDENT, "resident-endpoint", True)
    assert json.loads((tmp_path / "same.json").read_text(encoding="utf-8"))["process"] == _RESIDENT
    assert not coordinator.registration_lost()


@pytest.mark.asyncio
async def test_resident_keeps_acceptance_with_live_duplicate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _liveness(monkeypatch, {_RESIDENT})
    coordinator = await _resident(tmp_path, service_context.ServiceManagers(state_root=tmp_path))

    _overwrite_and_exit(tmp_path, monkeypatch, survives=True)

    assert not await coordinator.tick()
    current = GenerationRegistry(tmp_path).current()
    assert current is not None and current["process"] == _DUPLICATE
    assert json.loads((tmp_path / "same.json").read_text(encoding="utf-8"))["process"] == _DUPLICATE


@pytest.mark.asyncio
async def test_resident_does_not_reclaim_retired_record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _liveness(monkeypatch, {_RESIDENT})
    coordinator = await _resident(tmp_path, service_context.ServiceManagers(state_root=tmp_path))
    _overwrite_and_exit(tmp_path, monkeypatch, survives=False)
    with agents_generation_index.locked_index(tmp_path) as data:
        data["generations"]["same"]["retired"] = True

    assert not await coordinator.tick()
    current = GenerationRegistry(tmp_path).current()
    assert current is not None and current["process"] == _DUPLICATE


@pytest.mark.asyncio
async def test_auto_resume_continues_after_duplicate_exits(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._testing.agents_server_support import _manager_with_fake  # pylint: disable=import-outside-toplevel

    _liveness(monkeypatch, {_RESIDENT})
    async with _manager_with_fake("codex") as (manager, _backend):
        manager.sessions["waiting"] = SessionState(session_id="waiting", cwd=str(tmp_path), status="running", engine="codex")
        pool = service_context.ServiceManagers(state_root=tmp_path)
        caller = runtime_environment.CallerContext({"HOME": str(tmp_path)}, tmp_path)
        pool.conversations["parent"] = service_context.Conversation(manager, caller)
        await _resident(tmp_path, pool)
        _overwrite_and_exit(tmp_path, monkeypatch, survives=False)
        resumes: list[int] = []

        async def auto_resume(**_kwargs) -> bool:
            resumes.append(1)
            return False

        monkeypatch.setattr(manager, "_process_auto_resume", auto_resume)
        async with pool:
            async with asyncio.timeout(5):
                while not resumes:
                    await asyncio.sleep(0.05)
        manager.sessions.pop("waiting", None)
    current = GenerationRegistry(tmp_path).current()
    assert current is not None and current["process"] == _RESIDENT


@pytest.mark.asyncio
async def test_unpublished_startup_does_not_take_acceptance(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _liveness(monkeypatch, {_RESIDENT})
    coordinator = await _resident(tmp_path, service_context.ServiceManagers(state_root=tmp_path), published=False)
    _overwrite_and_exit(tmp_path, monkeypatch, survives=False)

    assert not await coordinator.tick()
    current = GenerationRegistry(tmp_path).current()
    assert current is not None and current["process"] == _DUPLICATE


_OLDER = "300:older"


async def _restored_to_older(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> ServiceCoordinator:
    """上書きした起動の終了で受付が旧版の世代へ戻り、上書きした起動が退役を記録した順序。  pyfltr: allow-comment"""
    _liveness(monkeypatch, {_RESIDENT})
    registry = GenerationRegistry(directory)
    registry.reserve("older", directory, "0.9.0")
    registry.publish("older", endpoint="older-endpoint", process=_OLDER)
    coordinator = await _resident(directory, service_context.ServiceManagers(state_root=directory))
    assert await coordinator.tick()
    duplicate = {"generation": "same", "process": _DUPLICATE, "endpoint": "duplicate-endpoint"}
    _liveness(monkeypatch, {_DUPLICATE, _OLDER})
    registry.write_ready(duplicate)
    registry.publish("same", endpoint=duplicate["endpoint"], process=_DUPLICATE)
    _liveness(monkeypatch, {_RESIDENT, _OLDER})
    restored = registry.restore()
    assert restored is not None and restored["generation"] == "older"
    registry.remove_ready("same", _DUPLICATE)
    registry.retire("same", _DUPLICATE)
    assert registry.generations()["same"]["retired"]
    return coordinator


@pytest.mark.asyncio
async def test_resident_reclaims_acceptance_restored_to_older_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-10、受付が旧版の世代へ戻った後、常駐が取り戻さず、同じ版の起動が失敗し続けた。  pyfltr: allow-comment"""
    coordinator = await _restored_to_older(tmp_path, monkeypatch)

    assert await coordinator.tick()
    current = GenerationRegistry(tmp_path).current()
    assert current is not None
    assert (current["generation"], current["process"], current["ready"]) == ("same", _RESIDENT, True)
    assert not current.get("retired")
    assert json.loads((tmp_path / "same.json").read_text(encoding="utf-8"))["process"] == _RESIDENT
    assert not coordinator.registration_lost()


@pytest.mark.asyncio
async def test_queries_and_new_connections_reach_resident_after_reclaim(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受付を取り戻した後、`atk agents`の照会と新しいMCPの接続（`ensure_service`）が常駐へ届く。  pyfltr: allow-comment"""
    coordinator = await _restored_to_older(tmp_path, monkeypatch)
    assert await coordinator.tick()
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: tmp_path)
    monkeypatch.setattr(service_transport, "process_visible", lambda process: process == _RESIDENT)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("same", "1.0.0"))
    launches: list[object] = []
    monkeypatch.setattr(service_forward, "_launch_service", lambda *args, **_kwargs: launches.append(args))
    requests: list[dict[str, Any]] = []

    def request_sync(target: dict[str, Any], method: str, _payload: object, **_kwargs: object) -> dict[str, Any]:
        requests.append({**target, "method": method})
        return target if method == "publish" else {"content": [{"type": "text", "text": "ok"}]}

    monkeypatch.setattr(service_rpc, "request_sync", request_sync)
    tool = next(iter(tool_commands.TOOLS))
    args = argparse.Namespace(agents_subcommand=tool, schema=False, arguments="{}", arguments_file=None, error_parser=None)
    assert tool_commands.dispatch(args, {"HOME": str(tmp_path)}) == 0
    caller = runtime_environment.CallerContext({"HOME": str(tmp_path)}, tmp_path)
    connected = service_forward.ensure_service(caller, tmp_path)
    assert (connected["process"], connected["endpoint"]) == (_RESIDENT, "resident-endpoint")
    assert not launches
    assert [(request["method"], request["process"], request["endpoint"]) for request in requests] == [
        ("public_call", _RESIDENT, "resident-endpoint"),
        ("publish", _RESIDENT, "resident-endpoint"),
    ]


@pytest.mark.asyncio
async def test_resident_does_not_reclaim_from_newer_generation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator = await _restored_to_older(tmp_path, monkeypatch)
    with agents_generation_index.locked_index(tmp_path) as data:
        data["generations"]["older"]["version"] = "2.0.0"

    await coordinator.tick()
    current = GenerationRegistry(tmp_path).current()
    assert current is not None and current["generation"] == "older"
