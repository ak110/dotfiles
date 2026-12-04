"""`_agents_server/manager_wait.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
# pylint: disable=protected-access
import argparse
import asyncio
import json
import logging
import os
import pathlib
import signal
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from agent_toolkit._agents_server import (
    agents_wait,
    notice_inbox,
    retained_results,
    shared_layout,
    shared_roots,
    state,
    status_file,
    wait_output,
    wait_targets,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import agents_exit_session, lane
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk.wi import process_loop_cli_monitor, process_loop_control
from agent_toolkit._atk.wi import process_loop_env as _pl_env
from agent_toolkit._atk.wi import process_loop_session as _pl_session
from agent_toolkit._common import session_registry
from agent_toolkit._common import wait_schedule as _wait_schedule
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    _assert_no_forbidden_keys,
    _complete,
    _default_identity_fields,
    _manager_with_fake,
    _set_wait_timeout,
    _write_notice,
    _writer_backed_manager,
    install_backend,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_wait_does_not_redeliver_only_terminal_result_at_timeout(tmp_path: pathlib.Path) -> None:
    """配送済みの完了sessionだけが残る待機は終了し、本文を再配送しない。"""
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        _complete(session, message="最終結果", error={"message": "補足"})
        manager.sessions[session.session_id] = session
        first = await manager.wait()
        second = await manager.wait()
        assert first == {
            "session_id": session.session_id,
            "status": "failed",
            "agent_message": "最終結果",
            "error": {"message": "補足"},
            **_default_identity_fields(),
        }
        assert second == {"session_id": session.session_id, "status": "expired"}
        _assert_no_forbidden_keys(first)


@pytest.mark.parametrize("previous_consumed", [False, True])
@pytest.mark.asyncio
async def test_reply_cleanup_preserves_a_result_published_before_delivery_returns(tmp_path, monkeypatch, previous_consumed):
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        session = state.SessionState("reply-generation", str(tmp_path), engine="codex", announced=True, turn_seq=1)
        manager.sessions[session.session_id] = session
        _complete(session, message="前の本文")
        writer.flush()
        if previous_consumed:
            claimed, error = retained_results.take_result(
                "root-session", session.session_id, "root.json", collector="observer", state_root=tmp_path
            )
            assert error is None and claimed is not None
        send = manager._send_with_resources

        async def finish_before_response(current, prompt):
            delivery = await send(current, prompt)
            _complete(session, message="新しい本文")
            await writer.flush_async()
            return delivery

        monkeypatch.setattr(manager, "_send_with_resources", finish_before_response)
        reply = await manager.send_message(session.session_id, "次の作業")
        assert reply["delivery"] == "reply_started"
        assert ("previous_result" in reply) == (not previous_consumed)
        published = writer.read_result(session.session_id)
        assert published is not None and published["turn_seq"] == 2 and published["agent_message"] == "新しい本文"
        assert not session.result_delivered
        assert (await manager.wait())["agent_message"] == "新しい本文"


@pytest.mark.asyncio
async def test_reply_leaves_second_turn_for_cli_while_first_turn_is_being_collected(tmp_path):
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        session = state.SessionState("overlap", str(tmp_path), announced=True, turn_seq=1)
        manager.sessions[session.session_id] = session
        _complete(session, message="最初の本文")
        await writer.flush_async()
        state.begin_reply(session)
        _complete(session, message="次の本文")
        await writer.flush_async()

        directory = shared_layout.results_directory("root-session", tmp_path)
        with retained_results._locked(directory / ".overlap.claim.lock"):
            sending = asyncio.create_task(manager.send_message(session.session_id, "続行"))
            done, _ = await asyncio.wait({sending}, timeout=2)
        response = await sending
        assert sending in done and response["delivery"] == "reply_started"
        assert "previous_result" not in response
        for expected in ("最初の本文", "次の本文"):
            result, error = writer.take_result(session.session_id, collector="cli")
            assert error is None and result is not None and result["agent_message"] == expected
        assert writer.take_result(session.session_id, collector="cli") == (None, None)


@pytest.mark.parametrize("operation", ["wait", "expired-wait", "stopped-wait", "kill", "stopped-kill"])
@pytest.mark.asyncio
async def test_result_lock_does_not_claim_the_result_or_withhold_notices(tmp_path, operation):
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        session = state.SessionState("receipt", str(tmp_path), announced=True, turn_seq=1)
        manager.sessions[session.session_id] = session
        session_registry.publish(
            session.session_id,
            state=session_registry.PublicationState.RESULT_COMPLETED,
            launcher_session_id="root-session",
            state_root=tmp_path,
        )
        _complete(session, message="本文")
        await writer.flush_async()
        if operation.startswith("expired"):
            manager._expire_session(session.session_id)
            await manager._wait_for_resource_release(session.session_id)
        if operation.startswith("stopped"):
            await manager.stop(session.session_id, retain_result=True)
        _write_notice(shared_layout.notices_directory("root-session", tmp_path), session.session_id, 1, "1", "連絡")
        directory = shared_layout.results_directory("root-session", tmp_path)
        with retained_results._locked(directory / ".receipt.claim.lock"):
            for attempt in range(2):
                if operation.endswith("wait"):
                    response = await manager.wait()
                    assert response["status"] == "running"
                else:
                    response = await manager.kill(session.session_id)
                    assert response["status"] == "completed" and not response["kill_requested"]
                assert response.get("notices", []) == ([{"body": "連絡"}] if attempt == 0 else [])
                assert "agent_message" not in response
        assert (await manager.wait())["agent_message"] == "本文"
        assert "agent_message" not in await manager.wait()


@pytest.mark.parametrize("operation", ["send", "wait", "kill", "expired-wait", "stopped-wait", "stopped-kill", "kill-stop"])
@pytest.mark.parametrize("expires", [False, True])
@pytest.mark.asyncio
async def test_result_survives_deadline_at_response_save_or_notices(tmp_path, monkeypatch, operation, expires):
    """保存・通知待ちで期限に達すれば原本を、期限内なら応答を通じて同じ終了結果を一度だけ渡す。"""
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        session = state.SessionState("response-boundary", str(tmp_path), announced=True, turn_seq=1)
        manager.sessions[session.session_id] = session
        session_registry.publish(
            session.session_id,
            state=session_registry.PublicationState.RESULT_COMPLETED,
            launcher_session_id="root-session",
            state_root=tmp_path,
        )
        _complete(session, message="診断本文", error={"message": "失敗理由"})
        await writer.flush_async()
        if operation.startswith("expired"):
            manager._expire_session(session.session_id)
            await manager._wait_for_resource_release(session.session_id)
        if operation.startswith("stopped"):
            await manager.stop(session.session_id, retain_result=True)
        _write_notice(shared_layout.notices_directory("root-session", tmp_path), session.session_id, 1, "1", "連絡")
        step = "_save_started_session" if operation == "send" else "_read_notices"
        if operation == "kill-stop":
            step = "stop"
        original = getattr(manager, step)
        boundary = asyncio.timeout(None)

        async def at_boundary(*args, **kwargs):
            value = await original(*args, **kwargs)
            if expires:
                boundary.reschedule(asyncio.get_running_loop().time())
                await asyncio.sleep(0)
            return value

        monkeypatch.setattr(manager, step, at_boundary)
        if operation == "send":
            call = manager.send_message(session.session_id, "次の依頼")
        elif operation.endswith("wait"):
            call = manager.wait()
        else:
            call = manager.kill(session.session_id, stop=operation == "kill-stop")
        if expires:
            with pytest.raises(TimeoutError):
                async with boundary:
                    await call
            result, error = writer.take_result(session.session_id, collector="cli")
            assert error is None
            assert writer.take_notices(session.session_id) == [{"body": "連絡"}]
        else:
            async with boundary:
                response = await call
            result = response["previous_result"] if operation == "send" else response
            if operation == "send":
                assert "notices" not in response
                assert writer.take_notices(session.session_id) == [{"body": "連絡"}]
            else:
                assert response["notices"] == [{"body": "連絡"}]
            if operation == "kill-stop":
                assert "agent_message" not in response
                result, error = writer.take_result(session.session_id, collector="cli")
                assert error is None
        assert not writer.take_notices(session.session_id)
        assert result is not None and result["agent_message"] == "診断本文"
        assert result["status"] == "failed" and result["error"] == {"message": "失敗理由"}
        await writer.flush_async()
        assert writer.take_result(session.session_id, collector="cli") == (None, None)


@pytest.mark.asyncio
async def test_wait_returns_first_available_session_and_retains_others(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        later = state.SessionState("later", str(tmp_path), engine="codex")
        earlier = state.SessionState("earlier", str(tmp_path), engine="codex")
        _complete(later, message="後")
        _complete(earlier, message="先")
        later.finalized_at = "2026-09-10T00:00:02+00:00"
        earlier.finalized_at = "2026-09-10T00:00:01+00:00"
        manager.sessions.update({later.session_id: later, earlier.session_id: earlier})

        response = await manager.wait()

        assert response["session_id"] == earlier.session_id
        assert response["agent_message"] == "先"
        assert later.result_delivered is False


@pytest.mark.asyncio
async def test_wait_delivers_each_terminal_result_to_single_waiter(tmp_path: pathlib.Path) -> None:
    """同時に待つ2件へ同じ終了時の結果を重複配送しない。"""
    async with _manager_with_fake("codex") as (manager, _):
        sessions = [state.SessionState(f"thread-{index}", str(tmp_path), engine="codex") for index in range(2)]
        for session in sessions:
            _complete(session, message=session.session_id)
            manager.sessions[session.session_id] = session

        responses = await asyncio.gather(*(manager.wait() for _ in range(2)))

        assert {response["session_id"] for response in responses} == {session.session_id for session in sessions}


@pytest.mark.asyncio
async def test_wait_does_not_redeliver_selected_terminal_result(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        completed = state.SessionState("thread-completed", str(tmp_path), engine="codex")
        running = state.SessionState("thread-running", str(tmp_path), engine="codex")
        _complete(completed, message="配送済み")
        manager.sessions.update({completed.session_id: completed, running.session_id: running})

        selected = await manager.wait()
        response = await manager.wait()

        assert selected["session_id"] == completed.session_id
        assert selected["agent_message"] == "配送済み"
        assert response["session_id"] == running.session_id
        assert response["status"] == "running"
        assert "agent_message" not in response


@pytest.mark.asyncio
async def test_wait_does_not_return_unfinished_result(tmp_path: pathlib.Path) -> None:
    """未終了sessionの待機上限応答は本文なしの現状態を返す。"""
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        manager.sessions[session.session_id] = session
        response = await manager.wait()
        assert response["session_id"] == session.session_id
        assert response["status"] == "running"
        assert response["progress"] == ""
        assert isinstance(response["elapsed_seconds"], int)
        assert response["elapsed_seconds"] >= 0


@pytest.mark.asyncio
async def test_wait_returns_running_notification_once(tmp_path: pathlib.Path) -> None:
    writer = status_file.StatusFileWriter(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    async with server_manager.AgentsServerManager(writer) as manager:
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", announced=True)
        manager.sessions[session.session_id] = session
        writer.activate()
        _set_wait_timeout(manager, 2.0)
        wait_task = asyncio.create_task(manager.wait())
        await asyncio.sleep(0)
        notices = shared_layout.notices_directory("root-session", tmp_path)
        _write_notice(notices, session.session_id, 2, "2026-09-06T00:00:02+00:00", "後の通知")
        _write_notice(notices, session.session_id, 1, "2026-09-06T00:00:01+00:00", "先の通知")

        response = await wait_task

        assert response["status"] == "running"
        assert "agent_message" not in response
        assert response["notices"] == [
            {"body": "先の通知"},
            {"body": "後の通知"},
        ]
        _set_wait_timeout(manager, 0.0)
        second = await manager.wait()
        assert "notices" not in second
        await manager.close()


@pytest.mark.asyncio
async def test_wait_returns_terminal_result_with_pending_notification(tmp_path: pathlib.Path) -> None:
    writer = status_file.StatusFileWriter(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    async with server_manager.AgentsServerManager(writer) as manager:
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", announced=True)
        _complete(session, message="最終結果")
        manager.sessions[session.session_id] = session
        writer.activate()
        notices = shared_layout.notices_directory("root-session", tmp_path)
        _write_notice(notices, session.session_id, 1, "2026-09-06T00:00:01+00:00", "終了前の通知")

        response = await manager.wait()

        assert response["status"] == "completed"
        assert response["agent_message"] == "最終結果"
        assert response["notices"] == [{"body": "終了前の通知"}]
        assert not any(notices.iterdir())
        await manager.close()


@pytest.mark.asyncio
async def test_wait_derives_timeout_from_the_main_bucket_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """待機上限はmainのbucketから1度だけ導出し、以降の呼び出しへ再利用する。"""
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        manager.sessions[session.session_id] = session
        requested_buckets: list[str] = []

        def fake_get_wait_timeout(request_bucket: str, **kwargs: Any) -> float:
            del kwargs
            requested_buckets.append(request_bucket)
            return 0.0

        monkeypatch.setattr(_wait_schedule, "get_wait_timeout", fake_get_wait_timeout)

        assert (await manager.wait())["status"] == "running"
        assert (await manager.wait())["status"] == "running"

        assert requested_buckets == ["main"]


@pytest.mark.asyncio
async def test_agents_wait_ignores_previous_turn_result_until_next_turn_finishes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    writer = status_file.StatusFileWriter(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    async with server_manager.AgentsServerManager(writer) as manager:
        install_backend(manager, "codex", FakeBackend(manager.sessions, "codex"))
        monkeypatch.setattr(
            _atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: [("codex", None, None)]
        )
        monkeypatch.setattr(manager, "_await_start_outcome", lambda _session: asyncio.sleep(0))
        writer.activate()

        started = await manager.start("execute", "実装", str(tmp_path))
        session = manager.sessions[started["session_id"]]
        _complete(session, message="結果A")
        writer.flush()
        assert (await manager.wait())["status"] == "completed"
        assert session.turn_seq == 1

        continued = await manager.send_message(session.session_id, "続行")
        assert continued["delivery"] == "reply_started"
        assert session.turn_seq == 2
        writer.flush()
        wait_task = asyncio.create_task(
            asyncio.to_thread(
                agents_wait.wait_for_result,
                environment={"CLAUDE_CODE_SESSION_ID": "root-session"},
                state_root=tmp_path,
            )
        )
        await asyncio.sleep(0.02)
        assert not wait_task.done()

        _complete(session, message="結果B")
        writer.flush()
        assert await wait_task == 0
        output = json.loads(capsys.readouterr().out)
        assert output["agent_message"] == "結果B"
        assert session.turn_seq == 2
        assert {"turn_seq", "finalized_at"}.isdisjoint(output)
        await manager.close()


@pytest.mark.asyncio
async def test_wait_returns_current_registry_state_after_replacement(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("claude") as (manager, _):
        original = state.SessionState("claude-replaced", str(tmp_path), engine="claude")
        manager.sessions[original.session_id] = original

        _set_wait_timeout(manager, 1.0)
        wait_task = asyncio.create_task(manager.wait())
        await asyncio.sleep(0)
        replacement = state.SessionState(original.session_id, str(tmp_path), engine="claude")
        _complete(replacement, message="差し替え後の結果")
        manager.sessions[original.session_id] = replacement
        await manager._notify_waiters()

        response = await wait_task

        assert response["status"] == "completed"
        assert response["agent_message"] == "差し替え後の結果"


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
async def test_expired_session_wait_returns_uncollected_result(engine: str, tmp_path: pathlib.Path) -> None:
    """両engineで保持期限後も最初のwaitへ結果本文を返す。"""
    async with _manager_with_fake(engine) as (manager, _):
        session = state.SessionState("expired", str(tmp_path), engine=engine)
        _complete(session)
        session.retention_deadline = asyncio.get_running_loop().time() - 1
        manager.sessions[session.session_id] = session
        response = await manager.wait()
        assert response == {"session_id": session.session_id, "status": "completed", "agent_message": "完了"}
        assert await manager.wait() == {"status": "expired"}
        assert "expired" not in manager.sessions
        assert manager.expired_sessions["expired"].result_delivered is True


@pytest.mark.asyncio
async def test_wait_returns_uncollected_result_from_expired_state(tmp_path: pathlib.Path) -> None:
    """退避済みの期限切れ状態から未回収の結果本文を返す。"""
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("expired", str(tmp_path))
        _complete(session, message="退避結果")
        manager.expired_sessions[session.session_id] = state.SessionResumeState.from_session(session)

        assert (await manager.show_session(session.session_id))["result_available"] is True
        response = await manager.wait()
        assert response == {"session_id": session.session_id, "status": "completed", "agent_message": "退避結果"}
        assert (await manager.show_session(session.session_id))["result_available"] is False


@pytest.mark.parametrize("expiry_at", ["response", "retention", "claim"])
@pytest.mark.asyncio
async def test_expiry_during_collection_does_not_republish_the_result(tmp_path, monkeypatch, expiry_at):
    """回収中に保持期限へ達しても、遅い解放保存から同じturnを再公開しない。"""
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        session = state.SessionState("expiry-race", str(tmp_path), engine="codex", announced=True)
        manager.sessions[session.session_id] = session
        _complete(session, message="一度だけの本文")
        await writer.flush_async()
        collected = asyncio.Event()
        release = asyncio.Event()
        release_expired = manager._release_expired_session
        prepare_response = manager._result_response_async
        retain = writer.retain_result_async
        claim = writer.take_result_async
        collect = manager._collect_wait_result
        collecting = False
        expired = False

        def expire_once():
            nonlocal expired
            if not expired:
                expired = True
                manager._expire_session(session.session_id)

        async def delay_release(value, snapshot, **kwargs):
            await release.wait()
            await release_expired(value, snapshot, **kwargs)

        async def expire_after_response(value, **kwargs):
            response = await prepare_response(value, **kwargs)
            if collecting and expiry_at == "response":
                expire_once()
            return response

        async def expire_during_retention(value, **kwargs):
            if collecting and expiry_at == "retention":
                expire_once()
            await retain(value, **kwargs)

        async def expire_during_claim(identifier, **kwargs):
            if collecting and expiry_at == "claim":
                expire_once()
            return await claim(identifier, **kwargs)

        async def observe_collection(value, **kwargs):
            nonlocal collecting
            collecting = True
            try:
                return await collect(value, **kwargs)
            finally:
                collecting = False
                collected.set()

        monkeypatch.setattr(manager, "_release_expired_session", delay_release)
        monkeypatch.setattr(manager, "_result_response_async", expire_after_response)
        monkeypatch.setattr(manager, "_collect_wait_result", observe_collection)
        monkeypatch.setattr(writer, "retain_result_async", expire_during_retention)
        monkeypatch.setattr(writer, "take_result_async", expire_during_claim)
        waiting = asyncio.create_task(manager.wait())
        try:
            await asyncio.wait_for(collected.wait(), timeout=5)
            release.set()
            first = await asyncio.wait_for(waiting, timeout=5)
            await manager._wait_for_resource_release(session.session_id)
            second = await manager.wait()
            assert first["agent_message"] == "一度だけの本文"
            assert second["status"] == "expired"
            assert "agent_message" not in second
            assert manager.expired_sessions[session.session_id].result_delivered
        finally:
            release.set()
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.asyncio
async def test_mcp_wait_skips_result_already_collected_by_cli(tmp_path: pathlib.Path) -> None:
    """共有結果ファイルをCLI待機が回収済みの場合、MCP待機は同じ結果を再配送しない。"""
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        collected = state.SessionState("terminal", str(tmp_path), engine="codex")
        running = state.SessionState("running", str(tmp_path), engine="codex")
        _complete(collected, message="回収済み本文")
        manager.sessions.update({collected.session_id: collected, running.session_id: running})
        writer.flush()

        claimed, error = retained_results.take_result(
            "root-session",
            collected.session_id,
            "root.json",
            collector="atk-agents-wait",
            state_root=tmp_path,
        )
        assert error is None
        assert claimed is not None and claimed["agent_message"] == "回収済み本文"

        response = await manager.wait()

        assert response["session_id"] == running.session_id
        assert "agent_message" not in response
        assert collected.result_delivered is True
        await manager.close()


@pytest.mark.parametrize("retained_state", ["expired", "stopped"])
@pytest.mark.asyncio
async def test_retained_wait_claims_result_after_another_collector_wins(tmp_path, monkeypatch, retained_state):
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        session = state.SessionState("retained-race", str(tmp_path), engine="codex", turn_seq=1)
        _complete(session, message="一度だけの退避本文")
        manager.sessions[session.session_id] = session
        writer.flush()
        manager.sessions.pop(session.session_id)
        retained = manager.expired_sessions if retained_state == "expired" else manager.stopped_sessions
        retained[session.session_id] = state.SessionResumeState.from_session(session)
        result_state = writer.result_state_async
        claims: list[dict[str, Any]] = []

        async def collect_after_observation(identifier, **kwargs):
            observed = await result_state(identifier, **kwargs)
            if observed == "published" and not claims:
                claimed, error = retained_results.take_result(
                    "root-session", identifier, "root.json", collector="observer", state_root=tmp_path
                )
                assert error is None and claimed is not None
                claims.append(claimed)
            return observed

        monkeypatch.setattr(writer, "result_state_async", collect_after_observation)
        response = await manager.wait()
        assert len(claims) == 1 and claims[0]["agent_message"] == "一度だけの退避本文"
        assert "agent_message" not in response
        assert response["status"] == "expired"


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_mcp_wait_drains_finished_flush_before_its_done_callback(tmp_path: pathlib.Path) -> None:
    """保存taskの終了callbackが未反映でも、CLI回収済み結果の待機とcloseを完了する。"""
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        collected = state.SessionState("terminal", str(tmp_path), engine="codex")
        running = state.SessionState("running", str(tmp_path), engine="codex")
        _complete(collected, message="回収済み本文")
        manager.sessions.update({collected.session_id: collected, running.session_id: running})
        writer._flush_scheduled()
        tasks = tuple(writer._flush_tasks)
        assert tasks

        for task in tasks:
            assert task.remove_done_callback(writer._flush_tasks.discard) == 1
        await asyncio.gather(*tasks)
        claimed, error = retained_results.take_result(
            "root-session", collected.session_id, "root.json", collector="atk-agents-wait", state_root=tmp_path
        )
        assert error is None and claimed is not None
        try:
            response = await manager.wait()
            assert response["session_id"] == running.session_id
            assert "agent_message" not in response
            assert collected.result_delivered
            assert not writer._flush_tasks
        finally:
            writer._flush_tasks.difference_update(tasks)
            await manager.close()
        assert all(task.done() for task in tasks)
        assert not writer.path.exists()


@pytest.mark.asyncio
async def test_take_result_rejects_collection_by_another_writer(tmp_path: pathlib.Path) -> None:
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        session = state.SessionState("terminal", str(tmp_path), engine="codex")
        _complete(session, message="所有者本文")
        manager.sessions[session.session_id] = session
        writer.flush()

        other, other_error = retained_results.take_result(
            "root-session",
            session.session_id,
            "other-writer.json",
            collector="atk-agents-wait",
            state_root=tmp_path,
        )

        assert other is None
        assert other_error is None
        assert writer.result_state(session.session_id) == "published"

        response = await manager.wait()

        assert response["session_id"] == session.session_id
        assert response["agent_message"] == "所有者本文"
        await manager.close()


@pytest.mark.asyncio
async def test_mcp_wait_collects_shared_result_exactly_once(tmp_path: pathlib.Path) -> None:
    """MCP待機は共有結果ファイルを1回だけ回収し、同じ結果を後続の回収処理へ残さない。"""
    async with _writer_backed_manager(tmp_path) as (manager, writer):
        session = state.SessionState("terminal", str(tmp_path), engine="codex")
        _complete(session, message="一度だけの本文")
        manager.sessions[session.session_id] = session
        writer.flush()
        result_path = shared_layout.results_directory("root-session", tmp_path) / f"{session.session_id}.json"
        assert result_path.exists()

        first = await manager.wait()

        assert first["session_id"] == session.session_id
        assert first["agent_message"] == "一度だけの本文"
        assert not result_path.exists()
        assert writer.result_state(session.session_id) == "unpublished"

        again, again_error = retained_results.take_result(
            "root-session",
            session.session_id,
            "root.json",
            collector="atk-agents-wait",
            state_root=tmp_path,
        )

        assert again is None
        assert again_error is None
        await manager.close()


@pytest.mark.asyncio
async def test_wait_keeps_the_session_after_returning_the_terminal_result(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("wait-keep", str(tmp_path), engine="codex")
        manager.sessions[session.session_id] = session

        assert (await manager.wait())["status"] == "running"
        _complete(session)
        with caplog.at_level(logging.INFO, logger="agent-toolkit.agents-server.mcp"):
            response = await manager.wait()

        assert response["status"] == "completed"
        assert response["agent_message"] == "完了"
        assert session.session_id in manager.sessions
        assert session.session_id not in manager.stopped_sessions
        assert not backend.release_calls
        assert "result_collected session_id=wait-keep collector=mcp-wait" in caplog.text

        assert await manager.stop(session.session_id) == {}
        assert session.session_id in manager.stopped_sessions
        assert backend.release_calls == [session.session_id]


@pytest.mark.asyncio
async def test_inherited_wait_keeps_other_targets_after_an_expired_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        for identifier in ("expired-notice", "running-child", "unrelated"):
            manager.sessions[identifier] = state.SessionState(identifier, str(tmp_path))

        async def retained(identifier: str, *, collector: str) -> dict[str, Any] | None:
            assert collector == "mcp-wait"
            if identifier == "expired-notice":
                manager.sessions.pop(identifier)
                return {"status": "expired", "notices": [{"body": "残っていた通知"}]}
            return None

        monkeypatch.setattr(manager, "_retained_result_response", retained)
        targets = {"expired-notice", "running-child"}
        first = await manager.wait(inherited_targets=targets)
        assert first["status"] == "running"
        assert first["notices"] == [{"body": "残っていた通知"}]
        second = await manager.wait(inherited_targets=targets)
        assert second["session_id"] == "running-child"
        assert second["status"] == "running"
        manager.sessions.pop("running-child")
        assert (await manager.wait(inherited_targets=targets))["status"] == "expired"
        manager.sessions.clear()


@pytest.mark.asyncio
async def test_inherited_wait_does_not_drain_unrelated_registration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        for identifier in ("running-child", "unrelated"):
            manager.sessions[identifier] = state.SessionState(identifier, str(tmp_path))

        drain = state.SessionState.drain_registration

        async def blocked_registration(session: state.SessionState) -> None:
            if session.session_id == "unrelated":
                raise RuntimeError("別の子の登録は未完了")
            await drain(session)

        with monkeypatch.context() as delayed:
            delayed.setattr(state.SessionState, "drain_registration", blocked_registration)
            response = await manager.wait(inherited_targets={"running-child"})
            assert response["session_id"] == "running-child" and response["status"] == "running"
            with pytest.raises(RuntimeError, match="別の子の登録は未完了"):
                await manager.wait()
        manager.sessions.clear()


@pytest.mark.asyncio
async def test_inherited_wait_keeps_other_targets_after_notice_from_collected_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        collected = state.SessionState("collected", str(tmp_path), announced=True)
        running = state.SessionState("running", str(tmp_path), announced=True)
        manager.sessions.update({child.session_id: child for child in (collected, running)})
        _complete(collected)
        collected.result_delivered = True
        path = tmp_path / "notice.json"
        path.touch()
        pending = notice_inbox.PendingNotice(path, "2026-11-24T00:00:00+00:00", "遅れて届いた通知")

        async def read_notices(identifier: str) -> list[notice_inbox.PendingNotice]:
            return [pending] if identifier == collected.session_id and path.exists() else []

        monkeypatch.setattr(manager, "_read_notices", read_notices)

        targets = {collected.session_id, running.session_id}
        notice = await manager.wait(inherited_targets=targets)
        assert notice["status"] == "running"
        assert notice["notices"] == [{"body": "遅れて届いた通知"}]
        assert (await manager.wait(inherited_targets=targets))["session_id"] == running.session_id


@pytest.mark.asyncio
async def test_inherited_wait_zero_does_not_repeat_scan_after_losing_result_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        child = state.SessionState("child", str(tmp_path), announced=True)
        _complete(child)
        manager.sessions[child.session_id] = child
        scans = 0

        async def retained(identifier: str, *, collector: str) -> None:
            nonlocal scans
            assert identifier == child.session_id and collector == "mcp-wait"
            scans += 1

        async def collected_elsewhere(session: state.SessionState) -> None:
            session.result_delivered = True

        monkeypatch.setattr(manager, "_retained_result_response", retained)
        monkeypatch.setattr(manager, "_collect_wait_result", collected_elsewhere)
        assert (await manager.wait(inherited_targets={child.session_id}))["status"] == "expired"
        assert scans == 1


@pytest.mark.asyncio
async def test_same_conversation_wait_after_restart_delivers_pending_output_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parent = "orchestrator-restart"
    children = {
        identifier: state.SessionState(identifier, str(tmp_path), engine="codex", announced=True)
        for identifier in ("finished-lane", "running-lane")
    }
    writer = status_file.StatusFileWriter(
        children, shared_roots.StatusFileIdentity(parent, "root.json", None), state_root=tmp_path
    )
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0)
    monkeypatch.setattr(agents_wait, "is_human_terminal", lambda: False)
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)

    def wait() -> tuple[int, dict[str, dict[str, Any]]]:
        code = agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": parent}, state_root=tmp_path)
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        by_session = {row["session_id"]: row for row in rows}
        assert len(rows) == len(by_session)
        return code, by_session

    writer.activate()
    try:
        assert wait()[0] == 3
        assert wait_targets.read_wait_targets(parent, "root.json", tmp_path) == (set(children), None)

        finished = children["finished-lane"]
        _complete(finished, message="再起動中に完了")
        writer.flush()
        notices = shared_layout.notices_directory(parent, tmp_path)
        _write_notice(notices, finished.session_id, 1, "2026-11-26T00:00:01+00:00", "終了前の通知")
        _write_notice(notices, "running-lane", 1, "2026-11-26T00:00:02+00:00", "進行中の通知")

        code, first = wait()
        assert code == 0
        assert set(first) == set(children)
        assert first["finished-lane"]["status"] == "completed"
        assert first["finished-lane"]["agent_message"] == "再起動中に完了"
        assert [notice["body"] for notice in first["finished-lane"]["notices"]] == ["終了前の通知"]
        assert first["running-lane"]["status"] == "running"
        assert [notice["body"] for notice in first["running-lane"]["notices"]] == ["進行中の通知"]
        assert "agent_message" not in first["running-lane"]

        writer.flush()
        code, second = wait()
        assert code == 3
        assert set(second) == {"running-lane"}
        assert second["running-lane"]["status"] == "running"
        assert "agent_message" not in second["running-lane"]
        assert "notices" not in second["running-lane"]
    finally:
        writer.deactivate()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linuxの対話CLIだけが対象")
@pytest.mark.parametrize("engine", ["codex", "agy"])
def test_linux_interactive_orchestrator_resume_restores_wait_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], engine: str
) -> None:
    identifier = "00000000-0000-0000-0000-000000000001"
    child = "running-lane"
    state_root = tmp_path / "agents-state"
    shared_layout.status_directory(identifier, state_root).mkdir(parents=True)
    wait_targets.retain_wait_targets(identifier, "root.json", [child], state_root)
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0)
    monkeypatch.setattr(agents_wait, "is_human_terminal", lambda: False)
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    process_loop_control.cmd_process_loop_resume(identifier)
    request = process_loop_control.read_resume_request()
    assert request is not None

    with late_descendant.held_process(tmp_path) as running_lane, late_descendant.held_process(tmp_path) as previous:
        owner = session_registry.ProcessIdentity.of(os.getpid())
        executor = session_registry.ProcessIdentity.of(running_lane.pid)
        assert owner is not None and executor is not None
        session_registry.publish(
            child,
            state=session_registry.PublicationState.PENDING_RUNNING,
            engine="codex",
            cwd=str(tmp_path),
            processes=(owner, executor),
            state_root=state_root,
        )
        old_host = psutil.Process(previous.pid)
        interactive_host = SimpleNamespace(
            pid=old_host.pid,
            exe=old_host.exe,
            create_time=old_host.create_time,
            is_running=old_host.is_running,
            terminal=lambda: "/dev/pts/test",
            cmdline=lambda: [engine],
        )
        monkeypatch.setattr(agents_exit_session.process_identity, "parents", lambda _process: iter([interactive_host]))
        monkeypatch.setattr(lane, "current_session_id", lambda: identifier)
        monkeypatch.setattr(lane, "cleanup_session", lambda _identifier, **_kwargs: {"retained": False})
        capsys.readouterr()
        assert agents_exit_session.main() == 0
        exited = json.loads(capsys.readouterr().out)
        assert (exited["status"], exited["host"], exited["pid"]) == ("terminating", engine, previous.pid)
        assert previous.wait(timeout=10) == -signal.SIGTERM
        assert running_lane.poll() is None

        def launch(argv, env, _cwd, **_kwargs):
            if engine == "codex":
                assert argv[:2] == ["codex", "resume"] and identifier in argv
                env = {**env, "CODEX_THREAD_ID": identifier}
            else:
                assert argv[0] == "agy" and argv[argv.index("--conversation") + 1] == identifier
            assert env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] == identifier
            identity = shared_roots.resolve_wait_identity(env, None, state_root)
            assert identity == shared_roots.StatusFileIdentity(identifier, "root.json", None)
            capsys.readouterr()
            assert agents_wait.wait_for_result(environment=env, state_root=state_root) == 3
            row = json.loads(capsys.readouterr().out)
            assert row["session_id"] == child and row["status"] == "running"
            assert "agent_message" not in row
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(process_loop_cli_monitor, "run_cli_session", launch)
        assert _pl_session.run_process_session(
            argparse.Namespace(resume=identifier, resume_request_id=request.request_id),
            tmp_path,
            "再開",
            {"PATH": os.environ["PATH"], _pl_env.PROCESS_LOOP_SESSION_ENV: "1"},
            orchestrator=engine,
            model="test",
            effort="high",
            resume_pending=True,
        )
