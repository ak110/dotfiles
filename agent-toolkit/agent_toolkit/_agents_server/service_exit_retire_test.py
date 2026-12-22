import contextlib
import pathlib
import uuid
from unittest.mock import Mock

import pytest

from agent_toolkit._agents_server import service, service_forward, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_shutdown_order_test import _idle_caller, _initialize_mcp, _launchable_source
from agent_toolkit._testing import service_lifetime


@pytest.mark.parametrize(
    ("coordinator_holds", "shutdown_exit", "expected"),
    [(None, False, True), (False, False, True), (True, False, False), (True, True, True)],
    ids=["no-coordinator", "nothing-to-move", "conversation-to-move", "shutdown-request"],
)
def test_exit_records_retirement_after_shutdown_request_with_finished_conversations(
    coordinator_holds: bool | None, shutdown_exit: bool, expected: bool
) -> None:
    """終了要求で抜けた世代は、担当のturnが終わった会話を残していても退役と記録する。

    会話を移す必要がある終了（引き継ぎ待ちの会話が残る）だけが退役の記録を省く。 pyfltr: allow-comment
    """
    coordinator = None if coordinator_holds is None else Mock(holds_handover=Mock(return_value=coordinator_holds))
    assert service._handed_over(coordinator, shutdown_exit=shutdown_exit) is expected  # noqa: SLF001


@pytest.mark.parametrize("reaccepted", [False, True])
def test_idle_exit_of_superseded_generation_stops_only_while_not_accepted(tmp_path: pathlib.Path, reaccepted: bool) -> None:
    """受付先でない世代のアイドル終了は、終了の開始を記録できた時だけ進む。  pyfltr: allow-comment"""
    registry = Mock()
    registry.current.return_value = {"generation": "G2", "process": "2:next"}
    registry.begin_stop.return_value = not reaccepted
    coordinator = Mock(directory=tmp_path, generation="G1", target={"process": "1:own"}, registry=registry)
    with contextlib.ExitStack() as cleanup:
        assert service._lock_idle_exit(coordinator, cleanup) is not reaccepted  # noqa: SLF001
    registry.begin_stop.assert_called_once_with("G1", "1:own")
    registry.withdraw_idle.assert_not_called()


@pytest.mark.timeout(60)
def test_superseded_service_retires_with_collected_session(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root, environment, caller, directory = _idle_caller(tmp_path, isolated=True)
    environment["CODEX_THREAD_ID"] = str(uuid.uuid4())
    setup = """
from agent_toolkit._agents_server import service_context, state, turn_state
_create = service_context.ServiceManagers._create_conversation
async def _create_collected(self, *args, **kwargs):
    conversation = await _create(self, *args, **kwargs)
    conversation.manager.sessions["finished-child"] = state.SessionState(
        "finished-child", str(conversation.caller.cwd), status="completed", result_delivered=True,
        turn_end=turn_state.TurnEnd.COMPLETED, publish_registry=False,
    )
    self.before_controls.__self__._schedule_move = lambda *args, **kwargs: None
    return conversation
service_context.ServiceManagers._create_conversation = _create_collected
service._IDLE_SECONDS = 3600
"""
    source, _retained, processes = _launchable_source(tmp_path, monkeypatch, setup=setup)
    with service_lifetime.guard(state_root):
        old = service_forward.ensure_service(caller, source)
        with service_transport.connect(old["endpoint"], old["process"]) as peer:
            service_transport.send(
                peer, {"environment": environment, "cwd": str(tmp_path), "connection_id": caller.connection_id}
            )
            assert service_transport.receive(peer) == {"ready": True, "protocol": 1}
            _initialize_mcp(peer, "retire-test")
            service_transport.send(
                peer, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list", "arguments": {}}}
            )
            assert not service_transport.receive(peer)["result"].get("isError")
        registry = GenerationRegistry(directory)
        monkeypatch.setattr(service_forward, "code_identity", lambda *_args: ("G2", "1.0.1"))
        new = service_forward.ensure_service(caller, source)
        assert new["generation"] == "G2"
        assert processes[0].wait() == 0, (directory / "G1.stderr.log").read_text(encoding="utf-8")
        assert registry.retired("G1", old["process"])
