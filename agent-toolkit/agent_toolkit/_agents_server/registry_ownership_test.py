"""所有移管と入れ子待機が同じ登録簿の世代を観測することを検証する。"""

import json
import multiprocessing
import os
import pathlib
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

# テストでは共通監視と所有移管の内部境界を直接検証する。
from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    codex,
    responses,
    resume_waits,
    retained_results,
    shared_sweep,
    state,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._common import session_registry, state_paths
from agent_toolkit._testing import legacy_registry, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    FakeCodexClient,
    _complete,
    _resume_test_manager,
    exited_process_identity,
    install_backend,
)
from agent_toolkit._testing.lock_probe import probe_lock

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.parametrize("registry_state", ["missing", "released", "unreadable", "terminal"])
@pytest.mark.asyncio
async def test_child_collected_during_registry_lookup_is_not_reintroduced(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, registry_state: str
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    if registry_state == "released":
        legacy_registry.release("child", reason="stopped")
    elif registry_state == "terminal":
        legacy_registry.publish("child", state=legacy_registry.PublicationState.RESULT_COMPLETED)
    elif registry_state == "unreadable":
        path = session_registry.registry_directory() / "child.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{", encoding="utf-8")
    async with server_manager.AgentsServerManager() as manager:
        backend = FakeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)
        parent = state.SessionState("parent", str(tmp_path), engine="codex")
        parent.live_child_session_ids.add("child")
        resume_waits.begin_auto_resume_wait(parent, {"status": "completed", "agent_message": "待機表明", "error": None})
        manager.sessions[parent.session_id] = parent
        resolve = session_registry.resolve

        def resolve_and_collect(identifier: str, **kwargs: Any) -> session_registry.SessionResolution:
            resolution = resolve(identifier, **kwargs)

            parent.live_child_session_ids.discard(identifier)
            parent.terminal_child_session_ids.discard(identifier)
            return resolution

        monkeypatch.setattr(session_registry, "resolve", resolve_and_collect)
        await manager._advance_child_session_wait(parent)
        assert not parent.live_child_session_ids
        assert not parent.terminal_child_session_ids
        assert backend.send_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude", "agy", "opencode"])
@pytest.mark.parametrize("missing", ["missing", "released", "unreadable"])
async def test_unobserved_child_stays_pending_until_terminal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str, missing: str
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    directory = session_registry.registry_directory(tmp_path)
    directory.mkdir(parents=True, exist_ok=True)
    if missing == "released":
        legacy_registry.release("child", reason="retention_expired")
    elif missing == "unreadable":
        (directory / "child.json").write_text("{", encoding="utf-8")
    async with server_manager.AgentsServerManager() as manager:
        backend = FakeBackend(manager.sessions, engine)
        install_backend(manager, engine, backend)
        parent = state.SessionState("parent", str(tmp_path), engine=engine)
        parent.live_child_session_ids.add("child")
        resume_waits.begin_auto_resume_wait(parent, {"status": "completed", "agent_message": "待機中: child", "error": None})
        manager.sessions[parent.session_id] = parent
        for _ in range(2):
            await manager._advance_child_session_wait(parent)
            assert parent.awaiting_auto_resume
            assert parent.live_child_session_ids == {"child"}
            assert not parent.result_available
            assert backend.send_calls == 0
        legacy_registry.publish("child", state=legacy_registry.PublicationState.PENDING_RUNNING, turn_seq=2)
        await manager._advance_child_session_wait(parent)
        assert backend.send_calls == 0
        legacy_registry.publish("child", state=legacy_registry.PublicationState.RESULT_COMPLETED, turn_seq=2)
        await manager._advance_child_session_wait(parent)
        assert backend.send_calls == 1
        assert "child" in backend.prompts[0]
        _complete(parent, message="子を確認した最終結果")
        response = await manager_conversation.wait(manager)
        assert response["agent_message"] == "子を確認した最終結果"
        assert "error" not in response
        await manager._advance_child_session_wait(parent)
        assert backend.send_calls == 1


def _lock_is_available(path: pathlib.Path) -> bool:
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    with receiver, sender:
        process = context.Process(target=probe_lock, args=(str(path), sender))
        process.start()
        sender.close()
        try:
            for expected in ("ready", "result"):
                assert receiver.poll(None), f"ロック照会の{expected}が未到達: exitcode={process.exitcode}"
                try:
                    kind, value = receiver.recv()
                except EOFError as error:
                    process.join()
                    raise AssertionError(f"ロック照会が{expected}の前に終了: exitcode={process.exitcode}") from error
                assert kind == expected, f"ロック照会の{expected}で{kind}: {value}"
            assert isinstance(value, bool)
            process.join()
            assert process.exitcode == 0
            return value
        finally:
            if process.is_alive():
                process.terminate()
                process.join()
            if process.is_alive():
                process.kill()
                process.join()
            process.close()


@pytest.mark.parametrize("operation", ["close", "handoff", "sweep"])
def test_registry_updates_hold_process_shared_lock(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    legacy_registry.publish(
        "child",
        state=legacy_registry.PublicationState.RESULT_INTERRUPTED,
        turn_seq=1,
        processes=(exited_process_identity(),),
        state_root=tmp_path,
    )
    path = session_registry.registry_directory(tmp_path) / "child.json"
    lock = path.parent / ".locks/child.lock"
    observed: list[bool] = []
    original_write = session_registry.atomic_write
    original_unlink = pathlib.Path.unlink

    def write(target: pathlib.Path, content: str, **kwargs: Any) -> None:
        observed.append(_lock_is_available(lock))
        original_write(target, content, **kwargs)

    def unlink(target: pathlib.Path, **kwargs: Any) -> None:
        if target == path:
            observed.append(_lock_is_available(lock))
        original_unlink(target, **kwargs)

    monkeypatch.setattr(session_registry, "atomic_write", write)
    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    if operation == "close":
        assert session_registry.close_orphaned("child", expected_owner=(None, 1), state_root=tmp_path)
    elif operation == "handoff":
        assert session_registry.claim_handoff("child", state_root=tmp_path) == ("claimed", None)
    else:
        stamp = time.time() - 8 * 24 * 60 * 60
        os.utime(path, (stamp, stamp))
        shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path)
    assert observed == [False]
    assert _lock_is_available(lock)


def test_registry_sweep_failure_preserves_record_and_guides_operator(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """登録簿の排他取得に失敗しても原本を保持し、確認操作と報告先を通知する。"""
    legacy_registry.publish("child", state=legacy_registry.PublicationState.RESULT_INTERRUPTED, turn_seq=1, state_root=tmp_path)
    path = session_registry.registry_directory(tmp_path) / "child.json"

    def denied(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("権限不足")

    monkeypatch.setattr(session_registry, "registry_lock", denied)
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path)
    assert path.is_file()
    assert str(path) in caplog.text and "権限不足" in caplog.text
    assert "使用状況と書込権限を確認" in caplog.text and "管理者へ報告" in caplog.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_public_wait_holds_unknown_child_then_collects_resumed_result_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0)
    monkeypatch.setattr(agents_wait, "is_human_terminal", lambda: False)
    async with (
        _resume_test_manager(monkeypatch, tmp_path) as (manager, writer),
        codex.AppServerManager(manager.sessions, manager._condition, root_session_id="root-session") as backend,
    ):
        install_backend(manager, "codex", backend)
        client = FakeCodexClient()
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        parent = await backend.start("親の作業", str(tmp_path))
        parent.announced = True
        item = {
            "type": "mcpToolCall",
            "id": "reply-child",
            "server": "agents_server",
            "tool": "send_message",
            "arguments": {"session_id": "child", "prompt": "残作業を続ける"},
            "result": {
                "structuredContent": responses.public_send_message_response({"delivery": "reply_started", "label": "子"})
            },
        }
        await backend._handle_notification(
            {"method": "item/completed", "params": {"threadId": parent.session_id, "item": item}}
        )
        assert parent.live_child_session_ids == {"child"}

        async def complete(message: str) -> None:
            parent.agent_message = message
            await backend._handle_notification(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": parent.session_id,
                        "turn": {"id": parent.turn_id, "status": "completed", "error": None},
                    },
                }
            )

        await complete("待機中: child")
        await manager._advance_child_session_wait(parent)
        # CLIへ現在の状態を渡すため、予約済みの保存と同じ排他で投影を書き込む。  pyfltr: allow-comment
        writer.flush()
        with pytest.raises(SystemExit) as waiting:
            atk.main(["agents", "wait", "--root-session-id", "root-session"])
        assert waiting.value.code == 3
        assert "待機中: child" not in capsys.readouterr().out
        legacy_registry.publish("child", state=legacy_registry.PublicationState.RESULT_COMPLETED, turn_seq=2)
        await manager._advance_child_session_wait(parent)
        assert sum(method == "turn/start" for method, _params in client.requests) == 2
        final_message = "状態: completed\n結果: 残作業を完了した結果"
        await complete(final_message)
        writer.flush()
        with pytest.raises(SystemExit) as collected:
            atk.main(["agents", "wait", "--root-session-id", "root-session"])
        assert collected.value.code == 0
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        result = next(row for row in rows if row.get("session_id") == parent.session_id)
        assert pathlib.Path(result["agent_message_path"]).read_text(encoding="utf-8") == final_message
        with pytest.raises(SystemExit) as consumed:
            atk.main(["agents", "wait", "--root-session-id", "root-session"])
        assert consumed.value.code == 3
        assert "agent_message_path" not in capsys.readouterr().out
        assert retained_results.read_retained_result("root-session", parent.session_id, tmp_path) is None
        assert sum(method == "turn/start" for method, _params in client.requests) == 2


@pytest.mark.parametrize("kind", ["root状態", "共有状態ファイル", "コンパクション記録と対応するlock"])
def test_shared_sweep_failure_preserves_original_and_guides_operator(
    kind: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """同じ掃引の各回収失敗で対象、例外、次操作、報告先と原本保持を確認する。"""
    (tmp_path / "agents-server").mkdir()
    if kind == "root状態":
        path = tmp_path / "agents-server" / "old-root" / "original"
    elif kind == "共有状態ファイル":
        path = session_registry.registry_directory(tmp_path) / "original.txt"
    else:
        path = shared_sweep.compaction_metrics.record_directory(tmp_path) / "original.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("原本", encoding="utf-8")
    os.utime(path, (1, 1))

    def denied(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("回収権限不足")

    if kind == "root状態":
        monkeypatch.setattr(shared_sweep.shutil, "rmtree", denied)
        target = path.parent
    else:
        monkeypatch.setattr(pathlib.Path, "unlink", denied)
        target = path
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path)
    assert path.read_text(encoding="utf-8") == "原本"
    assert str(target) in caplog.text and "回収権限不足" in caplog.text
    assert f"次の操作: {kind}の使用状況と書込権限を確認" in caplog.text
    assert "使用中なら保持する" in caplog.text
    assert "解消できない場合はこのログを添えて管理者へ報告する" in caplog.text
