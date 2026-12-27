import contextlib
import datetime
import pathlib
import sqlite3
import types
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    claude,
    resume_waits,
    runner,
    runner_manager,
    runner_wait,
    session_handoff,
    state,
    wait_summary,
)
from agent_toolkit._common import agents_db
from agent_toolkit._testing.runner_support import add_child, end_child

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.parametrize("delivery", ["reply_started", "reply_failed", "reply_ambiguous"])
@pytest.mark.asyncio
async def test_resume_receives_only_delivered_results(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    parent = "a2-parent"
    children = ["a2-a", "a2-b"]
    add_child(parent, None, status="running", label="親")
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
    for child in children:
        add_child(child, parent, status="completed", label="調査")
        session.record_child_activity(child)
    resume_waits.begin_auto_resume_wait(session, {"status": "completed", "agent_message": "待機中: a2-a, a2-b", "error": None})
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, parent)
        assert agent is not None
        manager = runner_manager.RunnerManager(agent, connection)

        async def send(current: state.SessionState, prompt: str) -> dict[str, str]:
            assert current is session
            assert runner_wait.collect(children, lambda *_: pytest.fail("二重受領"), lambda _: None) == 0
            agents_db.add_result(
                connection,
                children[0],
                2,
                {"status": "completed", "agent_message": "次の報告", "turn_seq": 2, "finalized_at": "t2"},
            )
            return {"delivery": delivery}

        sent = AsyncMock(side_effect=send)
        monkeypatch.setattr(manager, "_send_with_resources", sent)
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        prompt = sent.call_args.args[1]
        for child in children:
            assert wait_summary.body_block(child, "結果") in prompt
        pending = [(report["agent_id"], report["turn_seq"]) for report in agents_db.pending_reports(connection, children)]
        assert pending == (
            [(children[0], 2)] if delivery == "reply_started" else [(children[0], 1), (children[0], 2), (children[1], 1)]
        )
        await manager.close()


@pytest.mark.asyncio
async def test_notice_wakes_parent_before_the_child_finishes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="running", label="調査")
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
    session.record_child_activity("a2-child")
    resume_waits.begin_auto_resume_wait(session, {"status": "completed", "agent_message": "待機中: a2-child", "error": None})
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        manager = runner_manager.RunnerManager(agent, connection)
        sent = AsyncMock(return_value={"delivery": "reply_started"})
        monkeypatch.setattr(manager, "_send_with_resources", sent)
        agents_db.post(connection, "a2-child", "notice", {"body": "途中の確認", "sent_at": agents_db.now()})
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "途中の確認" in sent.call_args.args[1]
        assert "a2-child" in session.live_child_session_ids
        assert not agents_db.pending_reports(connection, ["a2-child"])
        await manager.close()


@pytest.mark.asyncio
async def test_long_result_is_saved_for_the_successor(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="completed", label="調査", received=True)
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
    session.record_child_activity("a2-child")
    resume_waits.begin_auto_resume_wait(session, {"status": "completed", "agent_message": "待機中: a2-child", "error": None})
    body = "長い調査結果" * (wait_summary.BODY_BUDGET_BYTES // 6)
    with agents_db.connect() as connection:
        agents_db.add_result(
            connection, "a2-child", 2, {"status": "completed", "turn_seq": 2, "finalized_at": "t2", "agent_message": body}
        )
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        manager = runner_manager.RunnerManager(agent, connection)
        sent = AsyncMock(return_value={"delivery": "reply_started"})
        monkeypatch.setattr(manager, "_send_with_resources", sent)
        await manager._advance_child_session_wait(session)
        prompt = sent.call_args.args[1]
        assert "長い調査結果" not in prompt
        saved = session_handoff._collected_wait_results(session.session_id)
        assert len(saved) == 1 and saved[0][0] == "a2-child"
        path = saved[0][1]
        assert f"agent_message_path={path}" in prompt and path.read_text(encoding="utf-8") == body
        assert not agents_db.pending_reports(connection, ["a2-child"])
        await manager.close()


@pytest.mark.parametrize("order", ["together", "during", "separate", "silent"])
@pytest.mark.asyncio
async def test_notice_and_completion_order(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str) -> None:
    add_child("a2-parent", None, status="running", label="親")
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
    for child in ("a2-a", "a2-b"):
        add_child(child, "a2-parent", status="running", label="調査")
        session.record_child_activity(child)
    pending = {"status": "completed", "agent_message": "待機中: a2-a, a2-b", "error": None}
    resume_waits.begin_auto_resume_wait(session, pending)
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        manager = runner_manager.RunnerManager(agent, connection)
        sent = AsyncMock(return_value={"delivery": "reply_started"})
        monkeypatch.setattr(manager, "_send_with_resources", sent)

        def finish(child: str) -> None:
            agents_db.answer(connection, agents_db.opening_request(connection, child) or 0, {})
            row = {"turn_seq": 1, "status": "completed", "finalized_at": "t"}
            agents_db.finish_turn(connection, child, turn_seq=1, row=row, result={**row, "agent_message": f"結果{child}"})

        if order != "silent":
            agents_db.post(connection, "a2-a", "notice", {"body": "途中の確認", "sent_at": agents_db.now()})
        if order == "during":
            finish("a2-b")
            detect = manager._children_to_deliver

            def detect_then_finish(current: state.SessionState) -> set[str]:
                notices = detect(current)
                finish("a2-a")
                return notices

            with monkeypatch.context() as patch:
                patch.setattr(manager, "_children_to_deliver", detect_then_finish)
                await manager._advance_child_session_wait(session)
        else:
            if order == "separate":
                await manager._advance_child_session_wait(session)
                sent.assert_awaited_once()
                resume_waits.begin_auto_resume_wait(session, pending)
            finish("a2-a")
            await manager._advance_child_session_wait(session)
            assert sent.await_count == int(order != "silent")
            assert session.live_child_session_ids == {"a2-b"}
            finish("a2-b")
            resume_waits.begin_auto_resume_wait(session, pending)
        await manager._advance_child_session_wait(session)
        prompts = [call.args[1] for call in sent.await_args_list]
        assert "".join(prompts).count("途中の確認") == int(order != "silent")
        assert all("".join(prompts).count(f"結果{child}") == 1 for child in ("a2-a", "a2-b"))
        assert "残りの子を待って" not in prompts[-1]
        assert not session.live_child_session_ids
        assert not agents_db.pending_reports(connection, ["a2-a", "a2-b"])
        await manager.close()


@contextlib.asynccontextmanager
async def _waiting_parent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, children: tuple[str, ...]
) -> AsyncGenerator[tuple[sqlite3.Connection, state.SessionState, runner_manager.RunnerManager, AsyncMock]]:
    add_child("a2-parent", None, status="running", label="親")
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
    for child in children:
        add_child(child, "a2-parent", status="running", label="調査")
        session.record_child_activity(child)
    message = f"待機中: {', '.join(children)}"
    resume_waits.begin_auto_resume_wait(session, {"status": "completed", "agent_message": message, "error": None})
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        manager = runner_manager.RunnerManager(agent, connection)
        sent = AsyncMock(return_value={"delivery": "reply_started"})
        monkeypatch.setattr(manager, "_send_with_resources", sent)
        yield connection, session, manager, sent
        await manager.close()


@pytest.mark.parametrize("command", [None, "ci", "agents-wait"])
@pytest.mark.asyncio
async def test_an_early_result_wakes_the_parent_while_another_child_runs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, command: str | None
) -> None:
    children = ("a2-first", "a2-next", "a2-long")
    now = datetime.datetime.now().astimezone()

    def ago(seconds: float) -> str:
        return (now - datetime.timedelta(seconds=seconds)).isoformat()

    async with _waiting_parent(tmp_path, monkeypatch, children) as (connection, session, manager, sent):
        pending = session.pending_result
        assert pending is not None
        if command is not None:
            waits = command == "agents-wait"
            session.live_tasks["task"] = state.LiveTask("local_bash", command, "t", waits_for_children=waits)
        end_child("a2-first", "結果first")
        end_child("a2-next", "結果next")
        await manager._advance_child_session_wait(session)
        sent.assert_not_awaited()

        connection.execute("UPDATE messages SET created_at=? WHERE agent_id='a2-first' AND kind='result'", (ago(600),))
        await manager._advance_child_session_wait(session)
        await manager._advance_child_session_wait(session)
        if command == "agents-wait":
            sent.assert_not_awaited()
            assert len(agents_db.pending_reports(connection, children)) == 2
            return
        sent.assert_awaited_once()
        prompt = sent.call_args.args[1]
        assert "結果first" in prompt and "結果next" in prompt and "残りの子" in prompt
        assert session.live_child_session_ids == {"a2-long"}
        # 引き継いだ後任は、渡した結果を保存先から、残りの子をDBから受け取る。 pyfltr: allow-comment(判断の理由)
        saved = {child for child, _path in session_handoff._collected_wait_results(session.session_id)}
        assert saved == {"a2-first", "a2-next"}
        assert [child["session_id"] for child in agents_db.unsettled_children("a2-parent")] == ["a2-long"]

        session.live_tasks.clear()
        resume_waits.begin_auto_resume_wait(session, pending)
        end_child("a2-long", "結果long")
        await manager._advance_child_session_wait(session)
        await manager._advance_child_session_wait(session)
        assert sent.await_count == 2
        assert "結果long" in sent.call_args.args[1] and "結果first" not in sent.call_args.args[1]


def _end_long_ago(connection: sqlite3.Connection, child: str) -> None:
    end_child(child, None)
    connection.execute("UPDATE agents SET updated_at='2026-12-01T00:00:00+09:00' WHERE id=?", (child,))


@pytest.mark.parametrize("fails", [None, "reply_failed", "reserved"])
@pytest.mark.asyncio
async def test_a_child_stopped_without_a_result_is_told_until_delivered(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fails: str | None
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (_connection, session, manager, sent):
        end_child("a2-child", None)
        if fails == "reserved":
            with agents_db.hold("report-a2-child"):
                await manager._advance_child_session_wait(session)
            sent.assert_not_awaited()
        elif fails is not None:
            sent.return_value = {"delivery": fails}
            await manager._advance_child_session_wait(session)
            sent.assert_awaited_once()
            sent.reset_mock()
            sent.return_value = {"delivery": "reply_started"}
        assert session.awaiting_auto_resume
        await manager._advance_child_session_wait(session)
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "a2-child" in sent.call_args.args[1]


@pytest.mark.parametrize("then", ["other-ends", "grace", "command-ends"])
@pytest.mark.asyncio
async def test_a_child_stopped_without_a_result_is_told_while_something_else_remains(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-stopped", "a2-long")) as (connection, session, manager, sent):
        if then == "command-ends":
            session.live_child_session_ids.discard("a2-long")
            session.live_tasks["task"] = state.LiveTask("local_bash", "ci", "t")
        end_child("a2-stopped", None)
        await manager._advance_child_session_wait(session)
        sent.assert_not_awaited()
        if then == "other-ends":
            end_child("a2-long", "結果long")
        elif then == "grace":
            _end_long_ago(connection, "a2-stopped")
        else:
            session.live_tasks.clear()
        await manager._advance_child_session_wait(session)
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        prompt = sent.call_args.args[1]
        assert "終わった子" in prompt and "a2-stopped" in prompt
        assert ("結果long" in prompt) == (then == "other-ends")
        assert session.live_child_session_ids == ({"a2-long"} if then == "grace" else set())


@pytest.mark.asyncio
async def test_an_idle_report_keeps_the_wait_for_a_child_stopped_without_a_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with (
        _waiting_parent(tmp_path, monkeypatch, ("a2-stopped",)) as (_connection, session, manager, sent),
        claude.ClaudeServerManager(client_factory=lambda _options: None) as backend,
    ):
        session.cli_turn_state = "running"
        end_child("a2-stopped", None)
        await manager._advance_child_session_wait(session)
        sent.assert_not_awaited()
        session.cli_turn_state = "idle"
        await backend._receive_idle(session)
        assert session.awaiting_auto_resume, "待機の表明を最終結果にした"
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "a2-stopped" in sent.call_args.args[1]


@pytest.mark.asyncio
async def test_a_child_the_parent_no_longer_waits_for_does_not_wake_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-long",)) as (connection, session, manager, sent):
        add_child("a2-dropped", "a2-parent", status="running", label="調査")
        session.record_child_activity("a2-dropped")
        _end_long_ago(connection, "a2-dropped")
        await manager._advance_child_session_wait(session)
        await manager._advance_child_session_wait(session)
        sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_followup_before_the_news_keeps_the_stopped_child(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-stopped", "a2-long")) as (connection, session, manager, sent):
        pending = session.pending_result
        assert pending is not None
        end_child("a2-stopped", None)
        await manager._advance_child_session_wait(session)
        parent: Any = types.SimpleNamespace(session=session, connection=connection, agent_id="a2-parent")
        state.begin_reply(session)
        runner.Runner._track_children(parent)
        resume_waits.begin_auto_resume_wait(session, pending)
        end_child("a2-long", "結果long")
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "a2-stopped" in sent.call_args.args[1] and "結果long" in sent.call_args.args[1]
