"""スーパーバイザーが使う、古い管理サービスの領域と、起こしの配送の記録。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit._agents_server import delivery_records, legacy_service, manager, mcp_tools
from agent_toolkit._atk.loop import children, runner, supervisor, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ids
from agent_toolkit._common import (
    payg_spending,
    runtime_environment,
    service_distribution,
    session_registry,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import _complete, _manager_with_fake


@pytest.fixture(name="home")
def _home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "home"
    for name in ("HOME", "USERPROFILE", "XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(home))
    for name in (service_distribution.SCOPE_ENV, service_distribution.UPDATE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(children, "_service_scope", None)
    server = children.AgentsServer(
        journal=lambda root: [],
        delivery=lambda root, session, ident: None,
        backlog=lambda _root, _writer: (),
    )
    monkeypatch.setattr(children, "_server", server)
    return home


def _child_directory(loop: runner._Loop) -> pathlib.Path:
    """子のatkが、古い管理サービスと起動の受付の記録を探す領域。  pyfltr: allow-comment"""
    environment = children.environment(loop.supervisor.supervisor_id)
    return legacy_service.directory(runtime_environment.CallerContext(environment, pathlib.Path.cwd()))


def test_a_recorded_scope_is_kept_and_a_new_supervisor_uses_the_normal_scope(
    tmp_path: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前の版のスーパーバイザーが隔離した領域で始めた担当を、更新の後も同じ領域で見つける。  pyfltr: allow-comment"""
    del home
    normal = service_distribution.normal_namespace(runtime_environment.CallerContext(os.environ, tmp_path))
    loop = runner._Loop(tmp_path / "new", launched_code=False)
    assert loop.supervisor.state.service_scope is None
    assert _child_directory(loop) == normal

    scope = f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{tmp_path / 'worktree'}"
    state = supervisor_records.State(supervisor_id="supervisor", service_scope=scope)
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "state.json").write_text(json.dumps(dataclasses.asdict(state)), encoding="utf-8")
    monkeypatch.setattr(children, "_service_scope", None)
    loop = runner._Loop(tmp_path / "old", launched_code=False)
    assert _child_directory(loop) == service_distribution.scoped_namespace(normal, scope)


def test_wake_checks_the_existing_receipt_without_sending_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = delivery_records.DeliveryRecords.under("root", tmp_path)
    assert records.reserve("orch", "reserved") is None
    assert records.reserve("orch", "unconfirmed") is None
    records.settle("orch", "unconfirmed", "reply_ambiguous")
    assert records.reserve("orch", "mine") is None
    records.settle("orch", "mine", "reply_started")
    assert records.reserve("orch", "before-send", attempt="attempt") is None
    records.not_delivered("orch", "before-send", "attempt")

    def delivery(root: str, session: str, ident: str) -> dict[str, str] | None:
        return delivery_records.DeliveryRecords.under(root, tmp_path).receipt(session, ident)

    server = children.AgentsServer(
        journal=lambda _: [],
        delivery=delivery,
        backlog=lambda _root, _writer: (),
    )
    monkeypatch.setattr(runner.children, "atk", lambda *_args, **_kwargs: pytest.fail("照会から送信しない"))
    ops = runner.AgentsOperations(tmp_path)
    ops.supervisor_id = "root"
    with children.bind_agents_server(server):
        assert ops.wake_status("orch", "mine") == supervisor_records.WakeResult.ACCEPTED
        assert ops.wake_status("orch", "before-send") == supervisor_records.WakeResult.RETRY
        for session, ident in (("other", "mine"), ("orch", "unknown"), ("orch", "reserved"), ("orch", "unconfirmed")):
            assert ops.wake_status(session, ident) == supervisor_records.WakeResult.UNCONFIRMED
        path = tmp_path / "agents-server" / "root" / "deliveries" / "orch.json"
        path.write_text("壊れたJSON", encoding="utf-8")
        assert ops.wake_status("orch", "mine") == supervisor_records.WakeResult.UNCONFIRMED


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation", "session_environment")
@pytest.mark.parametrize("mode", ["claim_busy", "budget", "accepted", "lost_acceptance", "write_failed", "unreadable"])
async def test_manager_receipt_controls_which_pending_wake_can_be_retried(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    loop = asyncio.get_running_loop()
    async with _manager_with_fake("claude") as (service_manager, backend):
        manager_conversation.use(monkeypatch, service_manager)
        session = manager.SessionState("8e1c6f0a-2b3d-4c5e-9f70-1a2b3c4d5e6f", str(tmp_path), engine="claude")
        sid = session.session_id
        deliver = backend.send_message
        fake = FakeOps(tmp_path)
        directory = tmp_path / "supervisor"
        checked = supervisor.Supervisor(directory, fake)
        checked.state.orchestrator = sid
        fake.status[sid] = "completed"
        fake.end("isolated-worker")
        records = delivery_records.DeliveryRecords.under(checked.supervisor_id, tmp_path)
        monkeypatch.setattr(service_manager, "_delivery_store", records)
        if mode == "write_failed":
            write = records._write

            def fail_after_reservation(recipient, marks):
                if any(isinstance(value, dict) and value.get("mark") == "accepted" for value in marks.values()):
                    raise OSError("受理直後の台帳更新に失敗した")
                write(recipient, marks)

            monkeypatch.setattr(records, "_write", fail_after_reservation)
        if mode == "claim_busy":
            _complete(session)
            service_manager.expired_sessions[sid] = manager.SessionResumeState.from_session(session)
            monkeypatch.setattr(session_registry, "claim_resume", lambda *_args, **_kwargs: False)
        elif mode == "budget":
            _complete(session)
            service_manager.sessions[sid] = session

            async def refuse(*_args: object, **_kwargs: object) -> None:
                raise payg_spending.Refused("実績・未計上の見込み・今回の見込みの合計が週予算を超える")

            monkeypatch.setattr(backend, "send_message", refuse)
        else:
            session.status = "running"
            service_manager.sessions[sid] = session

        operation = runner.AgentsOperations(directory)
        operation.supervisor_id = checked.supervisor_id
        monkeypatch.setattr(fake, "send_wake", operation.send_wake)
        monkeypatch.setattr(fake, "wake_status", operation.wake_status)
        requests: list[dict[str, Any]] = []

        async def send(request: dict[str, Any]) -> dict[str, Any]:
            return await mcp_tools.send_message(
                request["session_id"], prompt=request["prompt"], delivery_id=request["delivery_id"]
            )

        def command(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            assert args[:-1] == ["agents", "send-message", "--arguments-file"]
            request = json.loads(pathlib.Path(args[-1]).read_text(encoding="utf-8"))
            requests.append(request)
            result = asyncio.run_coroutine_threadsafe(send(request), loop)
            try:
                response = subprocess.CompletedProcess(args, 0, json.dumps(result.result(timeout=5)), "")
            except ActionableError as error:
                response = subprocess.CompletedProcess(args, 1, error.message, "")
            if len(requests) == 1 and mode not in ("accepted", "budget"):
                raise subprocess.TimeoutExpired(args, 180)
            return response

        def delivery(root: str, recipient: str, ident: str) -> dict[str, str] | None:
            return delivery_records.DeliveryRecords.under(root, tmp_path).receipt(recipient, ident)

        monkeypatch.setattr(children, "atk", command)
        with children.bind_agents_server(
            children.AgentsServer(
                journal=lambda _: [],
                delivery=delivery,
                backlog=lambda _r, _w: (),
            )
        ):
            await asyncio.to_thread(checked.step, NOW + 10, "gen-1")
            assert len(requests) == 1 and _ids(requests[0]["prompt"]) == ["end-1"]
            ident = requests[0]["delivery_id"]
            if mode == "claim_busy":
                assert records.known(sid, ident) == "not_delivered"
                assert not backend.send_calls and not backend.resume_calls
                service_manager.expired_sessions.pop(sid)
                session.status = "running"
                service_manager.sessions[sid] = session
            elif mode == "budget":
                assert records.known(sid, ident) == "not_delivered" and not backend.send_calls
                assert not checked.state.held_wake_items() and not checked.state.wake_release_required
                monkeypatch.setattr(backend, "send_message", deliver)
            elif mode == "write_failed":
                assert records.known(sid, ident) == "reserved" and backend.send_calls == 1
            else:
                assert records.known(sid, ident) == "accepted" and backend.send_calls == 1
            if mode == "unreadable":
                (tmp_path / "agents-server" / checked.supervisor_id / "deliveries" / f"{sid}.json").write_text(
                    "[]", encoding="utf-8"
                )
            again = supervisor.Supervisor(directory, fake)
            await asyncio.to_thread(again.step, NOW + 20, "gen-1")
        assert bool(again.state.held_wake_items()) == (mode == "unreadable")
        assert backend.send_calls == 1
        if mode in ("claim_busy", "budget"):
            assert len(requests) == 2 and _ids(requests[1]["prompt"]) == ["end-1"]
            assert requests[1]["delivery_id"] != ident
        else:
            assert len(requests) == 1
