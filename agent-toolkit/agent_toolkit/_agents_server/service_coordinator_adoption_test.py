# 取り込みを待つ間に置き換わった旧CLIの資源を、元の世代で閉じてから取り込み待ちを終えることを検証する。  pyfltr: allow-comment
# pylint: disable=protected-access

import pathlib
import types
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import service_rpc, state
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_coordinator_test import _coordinator
from agent_toolkit._agents_server.service_resources import ResourceBroker


def _superseded_adoption(coordinator: ServiceCoordinator, session: state.SessionState, backend: Any) -> tuple:
    """取り込みが初期化の期限で失敗した後、追送が新しいCLIで会話を再開した状態を作る。  pyfltr: allow-comment"""
    origin = ResourceBroker("G0")
    closed: list[str] = []

    async def close() -> None:
        closed.append("old-cli")

    identifier = origin.register({"close": close})
    session.engine = "claude"
    session.cwd = "/lane-13"
    manager: Any = coordinator.managers.conversations["parent"].manager
    manager._backends = {"claude": backend}
    manager._backend = lambda _engine: backend
    manager._service_paused = {session.session_id}
    backend._clients = {}
    backend._sdk_clients = {
        session.session_id: types.SimpleNamespace(transferred=False, resource=types.SimpleNamespace(identifier="new-cli"))
    }
    coordinator._pending_adoptions[session.session_id] = {
        "parent": "parent",
        "resource": {"identifier": identifier, "origin": {"generation": "G0", "process": "0:origin"}, "pid": 3058600},
        "auxiliary": {},
        "writer_session_id": None,
    }
    return origin, identifier, closed


@pytest.mark.asyncio
async def test_resource_superseded_by_new_cli_is_closed_at_origin_before_adoption_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取り込みを待つ間に新しいCLIで再開した会話は、旧CLIの資源を元の世代で閉じて取り込み待ちを終える。  pyfltr: allow-comment

    閉じずに保留だけを外すと、旧CLIは元の世代の子として残り、元の世代も資源を待って終了しない。
    """
    coordinator, session, backend = _coordinator(tmp_path, monkeypatch)
    origin, identifier, closed = _superseded_adoption(coordinator, session, backend)
    requests: list[str] = []

    async def deliver(target: dict, operation: str, arguments: dict, **_kwargs: Any) -> Any:
        assert target["generation"] == "G0"
        requests.append(operation)
        return await getattr(origin, operation)(**arguments)

    monkeypatch.setattr(service_rpc, "request", deliver)
    monkeypatch.setattr(origin, "owner_identity", coordinator._runtime.owner)
    origin._resources[identifier]["owner"] = coordinator._runtime.owner
    await coordinator._finish_adoption(session.session_id)
    assert requests == ["release", "discard"]
    assert closed == ["old-cli"]
    assert identifier not in origin._resources
    backend.adopt_session.assert_not_awaited()
    assert session.session_id not in coordinator._pending_adoptions
    assert not any("取り込み中" in item for item in coordinator._handover_holdings())


@pytest.mark.asyncio
async def test_superseded_resource_that_cannot_be_closed_stays_pending_and_is_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """旧CLIの資源を閉じられなければ、黙って外さず、所在を記録して次の巡回で再試行する。  pyfltr: allow-comment"""
    coordinator, session, backend = _coordinator(tmp_path, monkeypatch)
    _superseded_adoption(coordinator, session, backend)
    monkeypatch.setattr(service_rpc, "request", AsyncMock(side_effect=OSError("元の世代へ届かない")))
    with caplog.at_level("WARNING", logger="agent-toolkit.agents-server.service"):
        await coordinator._finish_adoption(session.session_id)
    assert session.session_id in coordinator._pending_adoptions
    assert any("取り込み中" in item for item in coordinator._handover_holdings())
    assert any(
        all(part in record.getMessage() for part in ("session=session", "pid=3058600", "cwd=/lane-13"))
        for record in caplog.records
    )
    backend.adopt_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_adoption_already_holding_the_same_resource_is_not_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取り込み済みの同じ資源を持つ会話では、保留を外すだけで資源を閉じない。  pyfltr: allow-comment"""
    coordinator, session, backend = _coordinator(tmp_path, monkeypatch)
    _origin, identifier, closed = _superseded_adoption(coordinator, session, backend)
    backend._sdk_clients[session.session_id].resource.identifier = identifier
    request = AsyncMock()
    monkeypatch.setattr(service_rpc, "request", request)
    await coordinator._finish_adoption(session.session_id)
    request.assert_not_awaited()
    assert not closed
    assert session.session_id not in coordinator._pending_adoptions
