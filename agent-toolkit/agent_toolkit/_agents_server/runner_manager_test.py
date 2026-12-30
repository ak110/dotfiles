import asyncio
import contextlib
import contextvars
import datetime
import json
import pathlib
import sqlite3
import time
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    claude,
    codex,
    codex_auto_reset,
    codex_reset,
    resume_waits,
    runner_manager,
    runner_wait,
    session_handoff,
    state,
    turn_state,
    wait_journal,
    wait_summary,
)
from agent_toolkit._atk import output_file
from agent_toolkit._common import agents_db, codex_usage_limit
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.codex_backend_support import _completed_turn, _InspectableAppServerManager, _overloaded_turn
from agent_toolkit._testing.runner_support import add_child, end_child

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.parametrize("delivery", ["reply_started", "reply_failed", "reply_ambiguous"])
@pytest.mark.asyncio
async def test_resume_receives_only_delivered_results(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    monkeypatch.setattr(runner_wait.steward, "ensure_for_open_agents", lambda _connection: None)
    parent = "a2-parent"
    children = ["a2-a", "a2-b"]
    add_child(parent, None, status="running", label="親")
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
    for child in children:
        add_child(child, parent, status="completed", label="調査")
    resume_waits.begin_auto_resume_wait(session, {"status": "completed", "agent_message": "待機中: a2-a, a2-b", "error": None})
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, parent)
        assert agent is not None
        manager = runner_manager.RunnerManager(agent, connection)

        agents_db.post(connection, children[0], "notice", {"body": "通知内容", "sent_at": agents_db.now()})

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
        if delivery == "reply_failed":
            assert session.status == "failed" and session.result_available
            assert session.error["unobservedSessions"] == children
            await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        prompt = sent.call_args.args[1]
        if delivery in {"reply_started", "reply_ambiguous"}:
            assert _read_results(prompt).count("結果") == 2
            assert _read_results(prompt).count("通知内容") == 1
        else:
            assert len(_result_paths(prompt)) == 3 and not any(path.exists() for path in _result_paths(prompt))
        for child in children:
            assert wait_summary.body_block(child, "結果") not in prompt
            assert f"session_id={child}" in prompt
        reports = agents_db.pending_reports(connection, children)
        pending = [(report["agent_id"], report["turn_seq"]) for report in reports if report["kind"] == "result"]
        assert len(reports) - len(pending) == int(delivery != "reply_started")
        assert pending == (
            [(children[0], 2)] if delivery == "reply_started" else [(children[0], 1), (children[0], 2), (children[1], 1)]
        )
        await manager.close()


@pytest.mark.asyncio
async def test_notice_wakes_parent_before_the_child_finishes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="running", label="調査")
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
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
        assert "途中の確認" not in sent.call_args.args[1]
        assert "途中の確認" in _read_results(sent.call_args.args[1])
        assert session.children.working == {"a2-child"}
        assert not agents_db.pending_reports(connection, ["a2-child"])
        await manager.close()


@pytest.mark.asyncio
async def test_long_result_is_saved_for_the_successor(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="completed", label="調査", received=True)
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
    resume_waits.begin_auto_resume_wait(session, {"status": "completed", "agent_message": "待機中: a2-child", "error": None})
    body = "長い調査結果" * (output_file.AUTO_SAVE_THRESHOLD_BYTES // 6)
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
        assert _result_paths(prompt) == [path] and _read_results(prompt) == body
        assert not agents_db.pending_reports(connection, ["a2-child"])
        await manager.close()


@pytest.mark.parametrize("folder", ["results", "with space"])
@pytest.mark.parametrize("order", ["together", "during", "separate", "silent"])
@pytest.mark.asyncio
async def test_notice_and_completion_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str, folder: str
) -> None:
    monkeypatch.setattr(wait_journal, "BODY_DIRECTORY", folder)
    add_child("a2-parent", None, status="running", label="親")
    session = state.SessionState("parent-session", str(tmp_path), engine="codex")
    for child in ("a2-a", "a2-b"):
        add_child(child, "a2-parent", status="running", label="調査")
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
            assert session.children.working == {"a2-b"}
            finish("a2-b")
            resume_waits.begin_auto_resume_wait(session, pending)
        await manager._advance_child_session_wait(session)
        prompts = [call.args[1] for call in sent.await_args_list]
        assert "".join(_read_results(p) for p in prompts).count("途中の確認") == int(order != "silent")
        assert all("".join(_read_results(p) for p in prompts).count(f"結果{child}") == 1 for child in ("a2-a", "a2-b"))
        assert "残りの子を待って" not in prompts[-1]
        assert not session.read_children().working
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
        assert "結果first" in _read_results(prompt) and "結果next" in _read_results(prompt) and "残りの子" in prompt
        assert session.children.working == {"a2-long"}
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
        assert "結果long" in _read_results(sent.call_args.args[1]) and "結果first" not in _read_results(sent.call_args.args[1])


@pytest.mark.parametrize("running", [False, True], ids=["ended-only", "another-runs"])
@pytest.mark.asyncio
async def test_a_final_result_is_returned_after_the_ended_child_is_received(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    children = ("a2-ended", "a2-long") if running else ("a2-ended",)
    final = {"status": "completed", "agent_message": "状態: completed\n結果: 子の結果はlogsで読んだ", "error": None}
    async with _waiting_parent(tmp_path, monkeypatch, children) as (connection, session, manager, sent):
        end_child("a2-ended", "子の結果")
        resume_waits.begin_auto_resume_wait(session, final)
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "子の結果" in _read_results(sent.call_args.args[1])
        assert not session.result_available
        assert not agents_db.pending_reports(connection, children)

        resume_waits.begin_auto_resume_wait(session, final)
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert session.status == "completed" and session.result_available
        assert session.agent_message == final["agent_message"]
        assert [child["session_id"] for child in agents_db.unsettled_children("a2-parent")] == list(children[1:])


@pytest.mark.parametrize("engine", ["codex", "claude"])
@pytest.mark.asyncio
async def test_a_final_result_stays_completed_when_the_ended_child_cannot_be_delivered(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    final = {"status": "completed", "agent_message": "状態: completed\n結果: 終えた", "error": None}
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-ended",)) as (connection, session, manager, sent):
        end_child("a2-ended", "子の結果")
        session.engine = engine
        if engine == "claude":
            install_backend(manager, "claude", claude.ClaudeServerManager(manager.sessions, manager._condition))
        sent.side_effect = RuntimeError("会話を再開できない")
        resume_waits.begin_auto_resume_wait(session, final)
        for _ in range(3):
            await manager._advance_child_session_wait(session)
        assert session.status == "completed" and session.result_available
        assert session.agent_message == final["agent_message"]
        assert len(agents_db.pending_reports(connection, ["a2-ended"])) == 1


@pytest.mark.asyncio
async def test_a_handoff_leaves_the_ended_child_to_the_successor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = "続行できない区分: context_handoff\n続行できない理由: 引き継ぎ記録は/tmp/handoff.md"
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-ended",)) as (connection, session, manager, sent):
        end_child("a2-ended", "子の結果")
        resume_waits.begin_auto_resume_wait(session, {"status": "completed", "agent_message": message, "error": None})
        await manager._advance_child_session_wait(session)
        sent.assert_not_awaited()
        assert session.result_available and session.agent_message == message
        assert len(agents_db.pending_reports(connection, ["a2-ended"])) == 1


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
            assert session.status == "failed" and session.result_available
            await manager._advance_child_session_wait(session)
            sent.assert_awaited_once()
            sent.reset_mock()
            sent.return_value = {"delivery": "reply_started"}
            state.begin_reply(session)
            resume_waits.begin_auto_resume_wait(
                session, {"status": "completed", "agent_message": "待機中: a2-child", "error": None}
            )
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
            end_child("a2-long", "結果long")
            agents_db.consume(connection, [report["id"] for report in agents_db.pending_reports(connection, ["a2-long"])])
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
        assert ("結果long" in _read_results(prompt)) == (then == "other-ends")
        assert session.children.working == ({"a2-long"} if then == "grace" else set())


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
        state.begin_reply(session)
        resume_waits.begin_auto_resume_wait(session, pending)
        end_child("a2-long", "結果long")
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "a2-stopped" in sent.call_args.args[1] and "結果long" in _read_results(sent.call_args.args[1])


@pytest.mark.asyncio
async def test_a_stopped_child_is_told_when_a_later_turn_names_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-stopped", "a2-long")) as (_connection, session, manager, sent):
        pending = session.pending_result
        assert pending is not None
        pending["agent_message"] = "待機中: a2-long"
        end_child("a2-stopped", None)
        await manager._advance_child_session_wait(session)
        end_child("a2-long", "結果long")
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "a2-stopped" not in sent.call_args.args[1]
        state.begin_reply(session)
        assert not resume_waits.holds_turn_result(session, "状態: completed")
        assert not resume_waits.holds_turn_result(session, "待機中: ci")
        assert resume_waits.holds_turn_result(session, "待機中: a2-stopped\n待機中: a2-long")
        resume_waits.begin_auto_resume_wait(session, {**pending, "agent_message": "待機中: a2-stopped"})
        await manager._advance_child_session_wait(session)
        await manager._advance_child_session_wait(session)
        assert sent.await_count == 2 and "a2-stopped" in sent.call_args.args[1]


@pytest.mark.parametrize("ended", ["completed", "failed", "starting"])
@pytest.mark.asyncio
async def test_a_stop_racing_with_the_end_or_the_start_is_told(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (connection, session, manager, sent):
        stop = agents_db.post(connection, "a2-child", "interrupt", {"stop": True})
        assert stop is not None
        opening = agents_db.opening_request(connection, "a2-child") or 0
        answers = {opening: {"error": {"message": "止めた"}} if ended == "starting" else {}, stop: {"status": ended}}
        if ended == "starting":
            row = {"status": "starting", "turn_seq": 1, "finalized_at": None}
            agents_db.update(connection, "a2-child", state="closed", row=row, answers=answers)
        else:
            row = {"status": ended, "turn_seq": 1, "finalized_at": "t"}
            agents_db.finish_turn(connection, "a2-child", turn_seq=1, row=row, result=None, answers=answers)
        await manager._advance_child_session_wait(session)
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "a2-child" in sent.call_args.args[1]


@pytest.mark.asyncio
async def test_each_stop_without_a_result_is_told_once(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (connection, session, manager, sent):
        pending = session.pending_result
        assert pending is not None
        for turn in (1, 2):
            resume_waits.begin_auto_resume_wait(session, pending)
            agents_db.answer(connection, agents_db.opening_request(connection, "a2-child") or 0, {})
            stop = agents_db.post(connection, "a2-child", "interrupt", {})
            assert stop is not None
            row = {"status": "interrupted", "turn_seq": turn, "finalized_at": f"t{turn}"}
            agents_db.finish_turn(
                connection, "a2-child", turn_seq=turn, row=row, result=None, answers={stop: {"status": "interrupted"}}
            )
            await manager._advance_child_session_wait(session)
            await manager._advance_child_session_wait(session)
            assert sent.await_count == turn


@pytest.mark.asyncio
async def test_an_interrupted_child_whose_result_was_received_does_not_wake_the_parent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-child", "a2-long")) as (connection, session, manager, sent):
        row = {"status": "interrupted", "turn_seq": 1, "finalized_at": "t"}
        stop = agents_db.post(connection, "a2-child", "interrupt", {})
        assert stop is not None
        opening = agents_db.opening_request(connection, "a2-child") or 0
        agents_db.finish_turn(
            connection,
            "a2-child",
            turn_seq=1,
            row=row,
            result={**row, "agent_message": "途中まで"},
            answers={opening: {}, stop: {}},
        )
        reports = agents_db.pending_reports(connection, ["a2-child"])
        agents_db.consume(connection, [report["id"] for report in reports])
        end_child("a2-long", "結果long")
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        assert "a2-child" not in sent.call_args.args[1]


@pytest.mark.asyncio
async def test_a_turn_ending_after_its_child_was_received_is_not_held(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (connection, session, manager, _sent):
        manager.track_children(session)
        state.begin_reply(session)
        end_child("a2-child", "結果")
        assert resume_waits.holds_turn_result(session)
        agents_db.consume(connection, [report["id"] for report in agents_db.pending_reports(connection, ["a2-child"])])
        assert not resume_waits.holds_turn_result(session)


@pytest.mark.parametrize("received", ["before-poll", "after-poll", "before-send"])
@pytest.mark.asyncio
async def test_a_received_child_is_not_a_reason_to_resume(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, received: str
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-a", "a2-b")) as (connection, session, manager, sent):

        def receive() -> None:
            with agents_db.connect() as other:
                reports = agents_db.pending_reports(other, ["a2-a"])
                agents_db.consume(other, [report["id"] for report in reports])

        end_child("a2-a", "結果a1")
        agents_db.add_result(
            connection, "a2-a", 2, {"status": "completed", "agent_message": "結果a2", "turn_seq": 2, "finalized_at": "t2"}
        )
        if received != "before-poll":
            await manager._advance_child_session_wait(session)
        if received != "before-send":
            receive()
            await manager._advance_child_session_wait(session)
        sent.assert_not_awaited()
        end_child("a2-b", "結果b")
        if received == "before-send":
            hold = runner_wait.reserve

            def receive_then_hold(*arguments: Any) -> bool:
                receive()
                return hold(*arguments)

            monkeypatch.setattr(runner_wait, "reserve", receive_then_hold)
        await manager._advance_child_session_wait(session)
        await manager._advance_child_session_wait(session)
        sent.assert_awaited_once()
        prompt = sent.call_args.args[1]
        assert "結果b" in _read_results(prompt)
        assert "a2-a" not in prompt


_STOPPED = "最後のターンの結果を残さずに終わった子: a2-child"


def _stop_child(connection: sqlite3.Connection, turn: int) -> None:
    agents_db.answer(connection, agents_db.opening_request(connection, "a2-child") or 0, {})
    stop = agents_db.post(connection, "a2-child", "interrupt", {})
    assert stop is not None
    row = {"status": "interrupted", "turn_seq": turn, "finalized_at": f"t{turn}"}
    agents_db.finish_turn(connection, "a2-child", turn_seq=turn, row=row, result=None, answers={stop: {}})


@pytest.mark.parametrize("before", ["unread-result", "received-result", "unread-notice"])
@pytest.mark.asyncio
async def test_a_stop_after_an_earlier_report_is_told_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, before: str
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (connection, session, manager, sent):
        pending = session.pending_result
        assert pending is not None
        if before == "unread-notice":
            agents_db.post(connection, "a2-child", "notice", {"body": "途中の確認", "sent_at": agents_db.now()})
        else:
            end_child("a2-child", "結果その1")
        if before == "received-result":
            agents_db.consume(connection, [report["id"] for report in agents_db.pending_reports(connection, ["a2-child"])])
        _stop_child(connection, 2)
        for _ in range(2):
            await manager._advance_child_session_wait(session)
            resume_waits.begin_auto_resume_wait(session, pending)
        sent.assert_awaited_once()
        prompt = sent.call_args.args[1]
        assert prompt.count(_STOPPED) == 1
        assert ("結果その1" in _read_results(prompt)) == (before == "unread-result")
        marks = connection.execute("SELECT key FROM settings WHERE key LIKE 'announced:silent:%'").fetchall()
        assert [mark["key"] for mark in marks] == ["announced:silent:a2-child:2:t2"]


@pytest.mark.parametrize("change", ["received", "restarted"])
@pytest.mark.asyncio
async def test_the_resume_tells_only_what_holds_when_it_is_sent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    async with _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (_connection, session, manager, sent):
        if change == "received":
            end_child("a2-child", "結果")
            session.codex_terminal_subagent_thread_ids.add("thread")
        else:
            end_child("a2-child", None)
        prepare = runner_wait.prepare

        def change_then_prepare(*arguments: Any, **options: Any) -> Any:
            with agents_db.connect() as other:
                if change == "received":
                    agents_db.consume(other, [report["id"] for report in agents_db.pending_reports(other, ["a2-child"])])
                else:
                    assert agents_db.post(other, "a2-child", "send", {"prompt": "続き"}) is not None
            return prepare(*arguments, **options)

        monkeypatch.setattr(runner_wait, "prepare", change_then_prepare)
        await manager._advance_child_session_wait(session)
        if change == "restarted":
            sent.assert_not_awaited()
            return
        sent.assert_awaited_once()
        prompt = sent.call_args.args[1]
        assert "thread" in prompt and "a2-child" not in prompt


@pytest.mark.parametrize(
    ("error", "hold"),
    [("serverOverloaded", turn_state.OverloadWait), ("usageLimitExceeded", turn_state.UsageLimitWait)],
)
@pytest.mark.parametrize("result", ["結果", None])
@pytest.mark.asyncio
async def test_a_turn_failing_before_the_receipt_waits_to_retry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, error: str, hold: type, result: str | None
) -> None:
    async with (
        _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (connection, session, manager, sent),
        _InspectableAppServerManager({session.session_id: session}) as backend,
    ):
        session.turn_id, session.turn_seq, session.availability_checked = "turn", 1, True
        limit = codex_usage_limit.UsageLimitState(int(time.time()) + 600, "five_hour")
        monkeypatch.setattr(codex_usage_limit, "from_thread", lambda _thread: limit)
        end_child("a2-child", result)

        async def fail_at_once(current: state.SessionState, _prompt: str) -> dict[str, str]:
            state.begin_reply(current)
            current.turn_id = "turn"
            current.agent_message = "待機中: a2-child"
            await backend.handle_notification(_overloaded_turn(current, error))
            return {"delivery": "reply_started"}

        sent.side_effect = fail_at_once
        await manager._advance_child_session_wait(session)
        assert isinstance(session.hold, hold)
        assert not agents_db.pending_reports(connection, ["a2-child"])
        assert not session.read_children().ended


@pytest.mark.parametrize("refused_by", ["turn/completed", "turn/start"])
@pytest.mark.parametrize("child", ["delivered", "reported", "taken", "taken-later", "stopped-later"])
@pytest.mark.asyncio
async def test_a_limit_only_tried_for_reset_waits_for_undelivered_children_first(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, child: str, refused_by: str
) -> None:
    async with (
        _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (connection, session, manager, sent),
        _InspectableAppServerManager({session.session_id: session}) as backend,
    ):
        session.turn_seq = 1
        limit = codex_usage_limit.UsageLimitState(int(time.time()) + 600, "weekly")
        monkeypatch.setattr(codex_usage_limit, "from_thread", lambda _thread: limit)
        monkeypatch.setattr(codex_reset, "should_wait", lambda *_args: False)
        monkeypatch.setattr(codex_auto_reset, "enabled", lambda: True)
        monkeypatch.setattr(codex_auto_reset, "resettable", lambda _limit: True)
        reset = AsyncMock()
        monkeypatch.setattr(backend, "_auto_reset_after_limit", reset)
        install_backend(manager, "codex", backend)
        if not child.endswith("later"):
            end_child("a2-child", "結果")
        manager.track_children(session)

        async def fail_at_once(current: state.SessionState, _prompt: str) -> dict[str, str]:
            state.begin_reply(current)
            current.turn_id = "turn"
            if refused_by == "turn/completed":
                await backend.handle_notification(_overloaded_turn(current, "usageLimitExceeded"))
            else:
                error = codex.JsonRpcResponseError("turn/start", -32600, "上限", {"codexErrorInfo": "usageLimitExceeded"})
                await backend._mark_failed(current, error, followup=True)
            return {"delivery": "reply_started"}

        if child == "delivered":
            sent.side_effect = fail_at_once
            await manager._advance_child_session_wait(session)
        else:
            await fail_at_once(session, "追送")
            assert isinstance(session.hold, turn_state.BackgroundWait) and session.status == "running"
            reset.assert_not_called()
            if child == "reported":
                assert agents_db.pending_reports(connection, ["a2-child"])
                return
            if child.endswith("later"):
                end_child("a2-child", None if child == "stopped-later" else "結果")
            agents_db.consume(connection, [row["id"] for row in agents_db.pending_reports(connection, ["a2-child"])])
            await manager._advance_pending_result(session)
        assert isinstance(session.hold, turn_state.UsageLimitWait) and session.status == "running"
        reset.assert_called_once()


@pytest.mark.parametrize("result", ["結果", None])
@pytest.mark.parametrize("failed_before", [False, True])
@pytest.mark.asyncio
async def test_a_followup_turn_ending_ahead_of_the_resume_keeps_the_undelivered_child(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, result: str | None, failed_before: bool
) -> None:
    async with (
        _waiting_parent(tmp_path, monkeypatch, ("a2-child",)) as (_connection, session, manager, sent),
        _InspectableAppServerManager({session.session_id: session}) as backend,
    ):
        outside = contextvars.copy_context()
        end_child("a2-child", result)

        async def followup() -> None:
            state.begin_reply(session)
            session.turn_id, session.agent_message = "turn", "待機中: a2-child"
            await backend.handle_notification(_completed_turn(session))

        async def lose_the_lock(current: state.SessionState, _prompt: str) -> dict[str, str]:
            await asyncio.create_task(followup(), context=outside)
            resume_waits.claim_hold(current)
            pytest.fail("先に届いた追送のターンへ、再開の本文を重ねて送った")

        async def fail_after_the_turn_begins(current: state.SessionState, _prompt: str) -> dict[str, str]:
            held = resume_waits.HeldTurn.of(current)
            state.begin_reply(current, preserve_waits=True)
            held.restore(current)
            return {"delivery": "reply_failed"}

        if failed_before:
            sent.side_effect = fail_after_the_turn_begins
            await manager._advance_child_session_wait(session)
            assert session.status == "failed" and session.result_available
            resume_waits.begin_auto_resume_wait(
                session, {"status": "completed", "agent_message": "待機中: a2-child", "error": None}
            )
            sent.reset_mock()
        sent.side_effect = lose_the_lock
        await manager._advance_child_session_wait(session)
        assert session.awaiting_auto_resume, "渡していない子が残るのに、待機の表明を最終結果にした"
        sent.side_effect = None
        await manager._advance_child_session_wait(session)
        assert sent.await_count == 2 and "a2-child" in sent.call_args.args[1]


def _result_paths(prompt: str) -> list[pathlib.Path]:
    paths = []
    for line in prompt.splitlines():
        if line.startswith(wait_summary.NOTICE_FILE_PREFIX):
            paths.append(pathlib.Path(line.removeprefix(wait_summary.NOTICE_FILE_PREFIX)))
        elif line.startswith(wait_summary.TERMINAL_LINE_PREFIX):
            value = line.split("agent_message_path=", 1)[1]
            name = json.JSONDecoder().raw_decode(value)[0] if value.startswith('"') else value.split()[0]
            if name != "なし":
                paths.append(pathlib.Path(name))
    return paths


def _read_results(prompt: str) -> str:
    assert wait_summary.WAIT_BODY_START_PREFIX not in prompt
    return "".join(path.read_text(encoding="utf-8") for path in _result_paths(prompt))


def test_unsaved_resume_result_keeps_the_whole_body() -> None:
    body = "未保存" * output_file.AUTO_SAVE_THRESHOLD_BYTES
    row = {"session_id": "child", "status": "completed", "agent_message": body}
    assert wait_summary.body_block("child", body) in wait_summary.render([row], for_resume=True, reference_only=True)
