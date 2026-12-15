"""公開試験専用の旧世代子プロセス。  pyfltr: allow-comment"""

PREVIOUS_GENERATION = """
import asyncio
import contextlib
import datetime
import os
import pathlib
import signal
import sys

from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import mcp_tools, service, service_io, service_transport, service_wire, state, turn_state
from agent_toolkit._agents_server.service_claude_io import SdkResource
from agent_toolkit._common import runtime_environment, session_registry

directory, parent, session_id, turn, failure, finish, mode = sys.argv[1:]
directory, failure, finish = pathlib.Path(directory), pathlib.Path(failure), pathlib.Path(finish)
generation = os.environ.get("TEST_AGENTS_PREVIOUS_GENERATION", "old")
listen = service_transport.listen


@contextlib.contextmanager
def failing_listen(address):
    with listen(address) as listener:
        accept = listener.accept

        def accept_or_fail():
            if failure.exists():
                raise OSError("試験で注入した受付の失敗")
            return accept()

        listener.accept = accept_or_fail
        yield listener


service_transport.listen = failing_listen


# 受理済みの新turnを保持し、更新の準備が始まった後の別の起動が受け付けられたかを記録する。
async def hold_turn(coordinator):
    from agent_toolkit._agents_server import service_coordinator

    default_freeze_seconds = service_coordinator._FREEZE_SECONDS
    # 短い期限は、保持したturnで最初の準備を取り消させるモードだけに使う。
    # 準備が成功するまで待つobserve_deliveredは既定の期限のまま動かす。
    if mode in {"hold_turn", "legacy_observation"}:
        service_coordinator._FREEZE_SECONDS = 0.2 if mode == "legacy_observation" else 1.0
    entered = asyncio.Event()

    async def observing():
        while not pathlib.Path("finish-hold").exists():
            await asyncio.sleep(0.05)

    async def held():
        async with coordinator.gate.admit(new_turn=True, session_id="held"):
            if mode == "observe_delivered":
                watcher = asyncio.create_task(coordinator.gate.observe_until_preparing(observing()))
                entered.set()
                await watcher
            else:
                entered.set()
                await observing()

    async def later():
        while not coordinator._updates:
            await asyncio.sleep(0.01)
        async with coordinator.gate.admit(new_turn=True, session_id="later"):
            # 最初の準備の取消の後は、成功を期待する公開が負荷によるイベントループの遅れで期限切れにならないよう既定へ戻す。
            service_coordinator._FREEZE_SECONDS = default_freeze_seconds
            pathlib.Path("later-admitted").touch()

    coordinator.held_turn = asyncio.create_task(held())
    coordinator.later_turn = asyncio.create_task(later())
    await entered.wait()
    pathlib.Path("turn-held").touch()


async def main():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signal.signal(signal.SIGTERM, lambda *_args: loop.call_soon_threadsafe(stop.set))
    serving = asyncio.create_task(service.run(directory, generation, stop=stop))
    while (managers := mcp_tools._SERVICE_MANAGERS) is None or managers.before_controls is None:
        if serving.done():
            await serving
        await asyncio.sleep(0.01)
    coordinator = managers.before_controls.__self__
    # 実際の世代は公開後の接続だけで会話を持つ。別の世代が公開中に会話を作ると、状態の射影がその世代へ転送され、
    # その世代が状態ファイルの書込主体として残る。
    while (current := coordinator.registry.current()) is not None and current["generation"] != generation:
        if serving.done():
            await serving
        await asyncio.sleep(0.01)
    if mode == "move_refused":
        async def owned_call(*_args):
            return {"move_required": True}

        async def move(identifier):
            assert identifier == session_id
            raise ConnectionRefusedError("試験で注入した移譲先の接続拒否")

        coordinator.owned_call = owned_call
        coordinator.move = move
    if mode == "delay_response":
        commit = coordinator.commit_update

        async def delay_response(token, current):
            await commit(token, current)
            pathlib.Path("commit-accepted").touch()
            await asyncio.sleep(60)

        coordinator.commit_update = delay_response
    caller = runtime_environment.CallerContext(dict(os.environ, CODEX_THREAD_ID=parent), pathlib.Path.cwd())
    with service_io.bind(coordinator._runtime), runtime_environment.bind(caller):
        async with managers.scope(CallToolRequestParams(name="list", arguments={}), identifier_override=parent) as manager:
            session = manager.sessions[session_id] = state.SessionState(
                session_id,
                str(pathlib.Path.cwd()),
                engine="claude" if mode == "raw" else "codex",
                turn_end=turn_state.TurnEnd[turn],
                publish_registry=True,
            )
            if mode == "move_refused":
                session.status = "running"
                session.announced = True
                session.turn_seq = 1
                session.record_turn_started("test-turn")
            if mode == "raw":
                async def close():
                    if not pathlib.Path("allow-close").exists():
                        pathlib.Path("close-attempted").touch()
                        raise OSError("試験で注入したcloseの失敗")
                    pathlib.Path("raw-closed").touch()

                runtime = coordinator._runtime
                identifier = runtime.broker.register({"close": close})
                await runtime.broker.emit(identifier, service_wire.CLAUDE_END)
                client = SdkResource(service_io.Resource(runtime, identifier, runtime.target))
                manager._backend("claude")._sdk_clients[session_id] = client
            if mode == "stop_recovery":
                session.status = "running"
                session.announced = True
                session.turn_seq = 1
                session.record_turn_started("test-turn")
                sibling = manager.sessions["other-child"] = state.SessionState(
                    "other-child", str(pathlib.Path.cwd()), engine="codex", turn_end=turn_state.TurnEnd.IN_PROGRESS
                )
                sibling.status = "running"

                move = coordinator._move

                async def retain_until_stop(identifier):
                    if identifier == session_id:
                        return {"moved": False}
                    return await move(identifier)

                coordinator._move = retain_until_stop
                writer = manager._status_writer
                discard = writer.discard_stopped_session_async

                async def fail_first_discard(*args, **kwargs):
                    failure = pathlib.Path("fail-stop-sync")
                    if failure.exists():
                        failure.unlink()
                        raise OSError("試験で注入した破棄後の同期失敗")
                    return await discard(*args, **kwargs)

                writer.discard_stopped_session_async = fail_first_discard

                async def release(received):
                    assert received is session
                    with pathlib.Path("released-session").open("a", encoding="utf-8") as output:
                        print(session_id, file=output)

                manager._backend("codex").release_session = release
            if mode in {"observe_delivered", "legacy_observation"}:
                session.status = "running"
                session.announced = True
                session.turn_seq = 1
                session.record_turn_started("test-turn")

                async def steer(received, body):
                    assert received is session and "確認中の指示" in body
                    with pathlib.Path("delivered-steer").open("a", encoding="utf-8") as output:
                        print("steered", file=output)
                    return {"delivery": "steered", "status": session.status}

                manager._backend("codex").send_message = steer
            await manager.save_control_state()
            if mode == "move_refused":
                session_registry.publish(
                    session_id,
                    state=session_registry.PublicationState.from_status("running", result_available=False),
                    engine="codex",
                    cwd=str(pathlib.Path.cwd()),
                    turn_seq=1,
                    owner_root_session_id=parent,
                    state_root=directory.parent.parent,
                )
    if mode in {"hold_turn", "observe_delivered", "legacy_observation"}:
        await hold_turn(coordinator)
    while not finish.exists() and not serving.done():
        await asyncio.sleep(0.05)
    if mode == "stop_recovery" and not serving.done():
        with managers._bound(managers.conversations[parent]):
            session.status = "completed"
            session.agent_message = "回収する終了結果"
            session.finalized_at = datetime.datetime.now().astimezone().isoformat()
            session.record_turn_completed()
            session.touch()
            await manager.save_control_state()
            pathlib.Path("terminal-result").touch()
    if mode in {"observe_delivered", "legacy_observation"}:
        session.status = "completed"
        session.agent_message = "旧世代の作業結果"
    session.record_turn_completed()
    if mode in {"observe_delivered", "legacy_observation"}:
        with managers._bound(managers.conversations[parent]):
            session.touch()
            await manager.save_control_state()
            # 偽のCodexも実際の完了通知と同じ境界を知らせ、次の監視周期まで移行を遅らせない。
            coordinator.boundary(session, None)
    await serving


pathlib.Path(__file__).with_suffix(".ready").touch()
asyncio.run(main())
"""
