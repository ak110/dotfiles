import pathlib
from unittest.mock import Mock

import pytest

from agent_toolkit._agents_server import service_rpc, service_transport, service_types
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator


@pytest.mark.parametrize(
    ("outcome", "acknowledged"),
    [
        ("aborted", True),
        ("released", True),
        ("committed", False),
        ("unknown", False),
        ({"bad": "result"}, False),
        (None, False),
    ],
)
@pytest.mark.asyncio
async def test_handover_error_carries_only_the_acknowledged_abort(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, outcome: object, acknowledged: bool
) -> None:
    target = {"generation": "candidate", "process": "candidate-process"}
    coordinator = ServiceCoordinator(target, tmp_path, ServiceManagers(), Mock(), Mock())
    previous: service_types.Peer = {"generation": "old", "process": "old-process"}

    async def request(target, operation, arguments, *, timeout):
        assert target == previous and operation == "abort_update" and arguments == {"token": "fixture-token"}
        assert timeout > 0
        if outcome is None:
            raise ConnectionRefusedError("fixture refused")
        return outcome

    monkeypatch.setattr(service_rpc, "request", request)
    monkeypatch.setattr(service_transport, "process_alive", lambda process: process == previous["process"])

    error = await coordinator._deferred(previous, "fixture-token", TimeoutError("fixture deferred"))

    assert error.abort_acknowledged is acknowledged
    assert error.abort_acknowledged_for == (("old", "old-process") if acknowledged else None)
    assert ("接続し直すか更新の公開を再試行" in str(error.next_action)) is acknowledged
