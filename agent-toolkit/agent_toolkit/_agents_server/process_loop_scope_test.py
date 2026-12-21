"""スーパーバイザーがコードの位置を移っても、会話の状態を持つagents_serverの管理領域を使い続けること。  pyfltr: allow-comment

2026-12-07 19:29のeuryaleでは、作業ツリー（公開前の配布物で隔離領域）から公開中の配布物（通常領域）へ起動し直した後、
子のatkが通常領域の管理サービスへつながり、隔離領域の管理サービスが持つ同じ会話の状態に触れられず止まった。
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult

from agent_toolkit._agents_server import delivery_records, manager, mcp_tools, service, service_transport, service_wire
from agent_toolkit._atk.loop import children, runner, supervisor, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ids
from agent_toolkit._common import (
    delegated_session,
    payg_spending,
    runtime_environment,
    service_distribution,
    session_registry,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.agents_server_support import _complete, _manager_with_fake

_REAL_ROOT = children.PLUGIN_ROOT


@pytest.fixture(name="home")
def _home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "home"
    for name in ("HOME", "USERPROFILE", "XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(home))
    for name in (service_distribution.SCOPE_ENV, service_distribution.UPDATE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(children, "_service_scope", None)
    server = children.AgentsServer(
        ensure=lambda caller: None,
        journal=lambda root: [],
        delivery=lambda root, session, ident: None,
        scope=lambda caller: service_transport.current_scope(caller, children.PLUGIN_ROOT),
        backlog=lambda _root, _writer: (),
    )
    monkeypatch.setattr(children, "_server", server)
    return home


def _distribution(tmp_path: pathlib.Path, name: str) -> pathlib.Path:
    root = tmp_path / name
    (root / "agent_toolkit").mkdir(parents=True)
    (root / "agent_toolkit" / "atk.py").write_text(f"# {name}\n", encoding="utf-8")
    # pyfltr: allow-comment 子の環境（`plugin_environment.direct_environment`）は依存の固定内容から依存環境を選ぶ。
    (root / "scripts").mkdir()
    lock = _REAL_ROOT / "scripts" / "launch.py.lock"
    (root / "scripts" / "launch.py.lock").write_bytes(lock.read_bytes())
    return root


def _child_caller(session_id: str) -> runtime_environment.CallerContext:
    """子のatk（`tool_commands._caller`）が管理サービスへ渡す呼出元。配布物は子のコードのroot。  pyfltr: allow-comment"""
    caller = runtime_environment.CallerContext(children.environment(session_id), pathlib.Path.cwd())
    return service_transport.plugin_caller(caller, children.PLUGIN_ROOT)


def _normal(home: pathlib.Path) -> pathlib.Path:
    environment = {"HOME": str(home), "XDG_STATE_HOME": str(home), service_distribution.UPDATE_ENV: "1"}
    return service_transport.namespace(runtime_environment.CallerContext(environment, home))


def _start_loop(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, root: pathlib.Path) -> runner._Loop:
    """起動し直しを表す。コードのrootを`root`にし、プロセスの中の固定を消して`_Loop`を作る。  pyfltr: allow-comment"""
    monkeypatch.setattr(children, "PLUGIN_ROOT", root)
    monkeypatch.setattr(children, "_service_scope", None)
    return runner._Loop(directory, launched_code=False)


async def _start_orchestrator(caller: runtime_environment.CallerContext, directory: pathlib.Path) -> dict[str, Any]:
    """`directory`の管理サービスへオーケストレーターの起動（`start`）を転送し、応答を返す。  pyfltr: allow-comment"""
    peer = SimpleNamespace(call=AsyncMock())
    start = AsyncMock(return_value=CallToolResult(content=[]))
    cleanup = SimpleNamespace(call=None, transfer=None, events=None, acknowledge=None, release=None, discard=None)
    await service._rpc(
        cast(Any, peer),
        service_wire.rpc_request(
            "public_call",
            {
                "parent": "supervisor",
                "caller": {"environment": dict(caller.environment), "cwd": str(caller.cwd), "connection_id": "child"},
                "params": {"name": "start", "arguments": {"cwd": str(caller.cwd)}},
            },
        ),
        cast(Any, cleanup),
        cast(Any, None),
        cast(Any, None),
        cast(Any, SimpleNamespace(directory=directory, call_tool=start, recover_owner=AsyncMock())),
    )
    return cast(dict[str, Any], peer.call.await_args.args[1])


@pytest.mark.asyncio
async def test_moving_from_the_worktree_to_the_published_distribution_keeps_the_isolated_scope(
    tmp_path: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _distribution(tmp_path, "worktree")
    published = _distribution(tmp_path, "published")
    normal = _normal(home)
    normal.mkdir(parents=True)
    service_distribution.publish(normal, service_distribution.identity(published))
    directory = tmp_path / "supervisor"

    first = _start_loop(directory, monkeypatch, worktree)
    isolated = service_transport.namespace(_child_caller(first.supervisor.supervisor_id))
    assert isolated != normal, "公開前の作業ツリーで動く間は隔離領域を使う"
    assert first.supervisor.state.service_scope == service_distribution.isolated_scope(normal, worktree)

    # pyfltr: allow-comment 修正前の決まり方: 公開中の配布物へ移ると子は通常領域へつながり、隔離領域の状態に触れられない。
    monkeypatch.setattr(children, "PLUGIN_ROOT", published)
    monkeypatch.setattr(children, "_service_scope", None)
    assert service_transport.namespace(_child_caller(first.supervisor.supervisor_id)) == normal

    restarted = _start_loop(directory, monkeypatch, published)
    assert restarted.supervisor.supervisor_id == first.supervisor.supervisor_id
    caller = _child_caller(restarted.supervisor.supervisor_id)
    assert service_transport.namespace(caller) == isolated
    assert caller.environment[delegated_session.CALLER_PLUGIN_ROOT_ENV] == str(published)
    response = await _start_orchestrator(caller, isolated)
    assert "error" not in response, "会話の状態を持つ隔離領域の管理サービスがオーケストレーターの起動を受け付ける"


def test_a_supervisor_recorded_in_the_normal_scope_stays_there_on_unpublished_code(
    tmp_path: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    published = _distribution(tmp_path, "published")
    unpublished = _distribution(tmp_path, "unpublished")
    normal = _normal(home)
    normal.mkdir(parents=True)
    service_distribution.publish(normal, service_distribution.identity(published))
    directory = tmp_path / "supervisor"

    first = _start_loop(directory, monkeypatch, published)
    assert first.supervisor.state.service_scope == service_distribution.NORMAL_SCOPE
    restarted = _start_loop(directory, monkeypatch, unpublished)
    assert service_transport.namespace(_child_caller(restarted.supervisor.supervisor_id)) == normal


def test_an_inherited_scope_is_recorded_and_kept_after_it_is_removed(
    tmp_path: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """euryaleの一時回避（unitの`Environment=`で領域を固定）が有効な間に起動したら、その領域を記録する。  pyfltr: allow-comment

    回避を外した後もその領域を使う。
    """
    published = _distribution(tmp_path, "published")
    normal = _normal(home)
    normal.mkdir(parents=True)
    service_distribution.publish(normal, service_distribution.identity(published))
    pinned = f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{tmp_path / 'worktree'}"
    directory = tmp_path / "supervisor"

    monkeypatch.setenv(service_distribution.SCOPE_ENV, pinned)
    first = _start_loop(directory, monkeypatch, published)
    assert first.supervisor.state.service_scope == pinned
    monkeypatch.delenv(service_distribution.SCOPE_ENV)
    restarted = _start_loop(directory, monkeypatch, published)
    assert children.environment(restarted.supervisor.supervisor_id)[service_distribution.SCOPE_ENV] == pinned
    assert service_transport.namespace(_child_caller(restarted.supervisor.supervisor_id)) == (
        service_distribution.scoped_namespace(normal, pinned)
    )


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
        ensure=lambda _caller: pytest.fail("照会から起動しない"),
        journal=lambda _: [],
        delivery=delivery,
        scope=lambda _: "isolated",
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
        monkeypatch.setattr(mcp_tools, "_MANAGER", service_manager)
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
                ensure=lambda _: None,
                journal=lambda _: [],
                delivery=delivery,
                scope=lambda _: "test",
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
