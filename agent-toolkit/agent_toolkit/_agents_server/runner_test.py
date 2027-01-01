from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import pathlib
import threading
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from agent_toolkit._agents_server import (
    claude,
    configured_model,
    manager,
    runner,
    runner_manager,
    runner_requests,
    session_errors,
)
from agent_toolkit._agents_server.claude_retry_flow_test import _limit
from agent_toolkit._atk import config, operations
from agent_toolkit._common import agents_db, agents_replacement, connection_limit, session_record_paths
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.agents_server_support import AssistantMessage, FakeClaudeClient, ResultMessage, SystemMessage
from agent_toolkit._testing.agents_server_support_backends import DelayedUnavailableBackend, FakeBackend
from agent_toolkit._testing.agents_server_support_common import _complete
from agent_toolkit._testing.config_support import observe_stopping_subscriptions

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_AGENT = "a2-one"


def _create(cwd: pathlib.Path, *, agent_id: str = _AGENT, model_type: str = "claude:haiku/low", **columns: Any) -> int:
    with agents_db.connect() as connection:
        message_id = agents_db.create(
            connection,
            agent_id=agent_id,
            owner_root="root",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            cwd=str(cwd),
            caller={"environment": dict(os.environ), "cwd": str(cwd)},
            plugin_root="",
            launch={"mode": "explore", "prompt": "作業", "model_type": model_type, "label": "l"},
            row={
                "turn_seq": 1,
                "status": "running",
                "engine": "claude",
                "model": "haiku",
                "effort": "low",
                "model_type": model_type,
                "label": "l",
            },
        )
        if columns:
            assignments = ", ".join(f"{name}=?" for name in columns)
            connection.execute(f"UPDATE agents SET {assignments}", tuple(columns.values()))  # noqa: S608 -- 列名は試験が書く
    return message_id


def _state() -> Any:
    with agents_db.connect() as connection:
        return agents_db.agent(connection, _AGENT)


@pytest.mark.parametrize("case", ["restricted", "unexpected", "quota_exhausted", "unavailable"])
def test_start_alerts_only_for_unexpected_failures(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    expected = "unexpected"
    if case == "restricted":
        expected = "一致する起動候補がありません"
        monkeypatch.setenv(connection_limit.ENV, "codex:subscription")
    elif case in ("quota_exhausted", "unavailable"):
        expected = "利用枠" if case == "quota_exhausted" else "利用枠と認証障害"
        cls = session_errors.CandidatesQuotaExhausted if case == "quota_exhausted" else session_errors.ActionableRuntimeError
        failure = session_errors.attach_start_failure(cls(expected, next_action="確認する"), case, [{"reason": expected}])
        monkeypatch.setattr(runner_manager.RunnerManager, "start", AsyncMock(side_effect=failure))
    else:
        monkeypatch.setattr(runner_manager.RunnerManager, "start", AsyncMock(side_effect=RuntimeError("unexpected")))
    logger = logging.getLogger("agent-toolkit.agents-server.runner")
    with contextlib.closing(logging.FileHandler(tmp_path / "agents-server.log", encoding="utf-8")) as handler:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(handler)
        try:
            for index in range(3):
                agent = f"a2-{index}"
                message = _create(tmp_path, agent_id=agent)
                assert runner.run(agent) == 0
                with agents_db.connect() as connection:
                    error = json.loads(agents_db.message(connection, message)["response"])["error"]
                assert expected in error["message"]
                if case in ("quota_exhausted", "unavailable"):
                    assert error["start_failure"] == {"kind": case, "excluded": [{"reason": expected}]}
        finally:
            logger.removeHandler(handler)
    row = next(row for row in operations.check(tmp_path, [], time.time()) if row["name"] == "agents-server.log")
    assert row["status"] == "ok"
    assert [item["count"] for item in row["candidates"]] == ([] if case in ("restricted", "quota_exhausted") else [3])


def test_leftovers_are_checked_until_they_stop(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "_retry_at", lambda _: 0.0)
    residual = ["pid 1"]
    checked: list[str | None] = []
    ran: list[str] = []

    async def run(self: runner.Runner) -> None:
        ran.append(self.run_id)

    monkeypatch.setattr(runner, "stop_leftovers", lambda run_id: checked.append(run_id) or list(residual))
    monkeypatch.setattr(runner.Runner, "run", run)
    _create(tmp_path, state="active", conv_id="conversation", run_id="R1")
    assert [runner.run(_AGENT), runner.run(_AGENT)] == [1, 1]
    assert checked == ["R1", "R1"] and ran == [] and _state()["run_id"] == "R1"
    residual.clear()
    assert runner.run(_AGENT) == 0
    assert checked[-1] == "R1" and len(ran) == 1


def test_failed_cleanup_retains_the_mark_until_the_next_send(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    residual = ["pid 1"]
    checked: list[str | None] = []
    monkeypatch.setattr(runner, "stop_leftovers", lambda run_id: checked.append(run_id) or list(residual))
    start = _create(tmp_path, state="active", conv_id="conversation", run_id="R1", fail_count=runner.MAX_FAILURES - 1)
    with agents_db.connect() as connection:
        agents_db.answer(connection, start, {})
        assert runner.run(_AGENT) == 1
        assert _state()["state"] == "done" and _state()["run_id"] == "R1"
        agents_db.post(connection, _AGENT, "send", {"prompt": "再開"})
    residual.clear()
    checked.clear()
    resume = AsyncMock()
    monkeypatch.setattr(runner.Runner, "run", resume)
    assert runner.run(_AGENT) == 0
    assert checked == ["R1"] and _state()["run_id"] is None
    resume.assert_awaited_once()


@pytest.mark.parametrize("ending", ["killed", "exception", "reboot", "after-reboot", "send"])
def test_repeated_runner_exits_before_cleanup(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ending: str) -> None:
    class Killed(BaseException):
        pass

    runs: list[str] = []

    async def stop(self: runner.Runner) -> None:
        runs.append(self.run_id)
        if ending == "exception":
            raise RuntimeError("例外で停止")
        raise Killed

    clock = time.time()
    monkeypatch.setattr(runner, "time", Mock(time=lambda: clock))
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner.Runner, "run", stop)
    start = _create(tmp_path, state="active", conv_id="conversation")
    with agents_db.connect() as connection:
        agents_db.answer(connection, start, {})
        if ending == "send":
            agents_db.update(connection, _AGENT, state="done")
            agents_db.post(connection, _AGENT, "send", {"prompt": "追加の指示"})
        if ending == "after-reboot":
            with pytest.raises(Killed):
                runner.run(_AGENT)
            agents_db.update(connection, _AGENT, engine_start=psutil.boot_time() - 60)
            runs.clear()
        for attempt, delay in enumerate((10, 20, 40, 80, 0), 1):
            if ending == "exception":
                assert runner.run(_AGENT) == 1
            else:
                with pytest.raises(Killed):
                    runner.run(_AGENT)
                if ending == "reboot":
                    agents_db.update(connection, _AGENT, engine_start=psutil.boot_time() - 60)
                    assert agents_db.runnable(connection, clock)
                    continue
                assert runner.run(_AGENT) == 0
            assert len(runs) == attempt
            if delay:
                assert _state()["fail_count"] == attempt
                assert runner.run(_AGENT) == 0
                assert len(runs) == attempt and _state()["retry_at"] == clock + delay
                clock += delay
                assert not agents_db.runnable(connection, clock - 0.1)
                assert agents_db.runnable(connection, clock)
        if ending == "reboot":
            with pytest.raises(Killed):
                runner.run(_AGENT)
            assert len(runs) == 6 and _state()["fail_count"] == 0
            return
        assert not agents_db.runnable(connection, float("inf"))
        (report,) = agents_db.pending_reports(connection, [_AGENT])
        result = json.loads(report["body"])
        assert result["status"] == "failed" and "5回" in result["error"]["message"]
        assert ("強制終了" if ending != "exception" else "例外で停止") in result["error"]["message"]
        assert _state()["run_id"] is None
        agents_db.post(connection, _AGENT, "send", {"prompt": "再開"})
        resume = AsyncMock()
        monkeypatch.setattr(runner.Runner, "run", resume)
        assert runner.run(_AGENT) == 0
        resume.assert_awaited_once()
        assert _state()["fail_count"] == 0 and _state()["retry_at"] is None


@pytest.mark.parametrize("endless", [False, True])
def test_leftovers_started_while_stopping_are_stopped(monkeypatch: pytest.MonkeyPatch, endless: bool) -> None:
    running = [Mock(pid=-1)]
    reclaimed: list[int] = []

    def reclaim(targets: list[Mock], **_options: Any) -> list[Mock]:
        reclaimed.extend(target.pid for target in targets)
        running[:] = [Mock(pid=-1 - len(reclaimed))] if endless or len(reclaimed) == 1 else []
        return []

    monkeypatch.setattr(runner, "_marked_processes", lambda _run_id: list(running))
    monkeypatch.setattr(runner.process_tree, "reclaim_processes", reclaim)
    monkeypatch.setattr(runner.process_tree, "describe", lambda process: f"pid {process.pid}")
    assert bool(runner.stop_leftovers("R1")) is endless
    assert reclaimed == list(range(-1, -1 - (runner.MAX_SWEEPS if endless else 2), -1))


def test_finished_run_leaves_detached_processes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[str | None] = []
    monkeypatch.setattr(runner, "stop_leftovers", lambda run_id: checked.append(run_id) or [])
    message_id = _create(tmp_path)
    with agents_db.connect() as connection:
        agents_db.answer(connection, message_id, {})
        agents_db.finish_turn(connection, _AGENT, turn_seq=1, row={"turn_seq": 1, "status": "completed"}, result=None)
        agents_db.post(connection, _AGENT, "interrupt", {})
        assert runner.run(_AGENT) == 0
        agents_db.post(connection, _AGENT, "close", {})
    assert runner.run(_AGENT) == 0
    assert checked == [None, None] and _state()["state"] == "closed"


@pytest.mark.parametrize("answered", [False, True])
@pytest.mark.parametrize("record", ["missing", "empty"])
def test_start_lost_before_its_input_was_recorded_is_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, answered: bool, record: str
) -> None:
    path = tmp_path / "record.jsonl"
    path.write_text('{"type": "system"}\n', encoding="utf-8")
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _id: (path,) if record == "empty" else ())
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner, "_retry_at", lambda _: 0.0)
    message_id = _create(tmp_path, state="active", conv_id="conversation", run_id="R1")
    with agents_db.connect() as connection:
        agents_db.take(connection, message_id, "R1")
        if answered:
            agents_db.answer(connection, message_id, {})
        assert runner.run(_AGENT) == 0 and _state()["fail_count"] == 1
        assert runner.run(_AGENT) == 0
        reports = agents_db.pending_reports(connection, [_AGENT])
        response = json.loads(agents_db.message(connection, message_id)["response"])
    if answered:
        assert _state()["state"] == "done"
        assert "確かめられない" in json.loads(reports[0]["body"])["error"]["message"]
    else:
        assert _state()["state"] == "closed" and "確かめられない" in response["error"]["message"]


def test_handoff_lost_before_its_input_was_recorded_returns_to_the_previous_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _id: ())
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    start = _create(tmp_path)
    with agents_db.connect() as connection:
        agents_db.update(connection, _AGENT, conv_id="previous", opening=start, resume={"saved": "previous"}, state="done")
        agents_db.answer(connection, start, {})
        before = _state()
        request = agents_replacement.request_replacement(
            connection,
            _AGENT,
            {},
            owner_root="root",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            caller=None,
            plugin_root="",
        )
        assert request is not None
        agents_db.take(connection, request, "R1")
        agents_db.update(connection, _AGENT, conv_id="lost", opening=request, resume={"saved": "lost"}, state="active")
        assert runner.run(_AGENT) == 0
        response = json.loads(agents_db.message(connection, request)["response"])
        assert "確かめられない" in response["error"]["message"] and agents_db.open_requests(connection, _AGENT) == []
    assert [_state()[name] for name in ("state", "conv_id", "resume")] == [
        before[name] for name in ("state", "conv_id", "resume")
    ]


def _use_claude_client(monkeypatch: pytest.MonkeyPatch, factory: Callable[[Any], FakeClaudeClient]) -> None:
    def backend(self: runner_manager.RunnerManager, engine: str) -> Any:
        if engine not in self._backends:
            self._backends[engine] = claude.ClaudeServerManager(self.sessions, self._condition, client_factory=factory)
        return self._backends[engine]

    monkeypatch.setattr(runner_manager.RunnerManager, "_backend", backend)


@pytest.mark.parametrize("model_type", ["execute", "orchestrate"])
@pytest.mark.parametrize("worked", [False, True])
def test_credit_shortage_moves_to_subscription_in_the_runner(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, model_type: str, worked: bool
) -> None:
    observe_stopping_subscriptions()
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=test-api-key\n")
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{model_type.upper()}_MODEL", "claude:haiku/low")
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    options_seen: list[Any] = []

    def factory(options: Any) -> FakeClaudeClient:
        options_seen.append(options)
        identifier = options.resume or "conversation"
        if len(options_seen) == 1:
            work = [AssistantMessage("着手")] if worked else []
            messages = [SystemMessage(identifier), *work, ResultMessage("Credit balance is too low", is_error=True)]
        else:
            messages = [SystemMessage(identifier), AssistantMessage("再開"), ResultMessage("状態: completed\n結果: 完了")]
        return FakeClaudeClient([messages])

    _use_claude_client(monkeypatch, factory)
    _create(tmp_path, model_type=model_type)
    assert runner.run(_AGENT) == 0
    with agents_db.connect() as connection:
        (report,) = agents_db.pending_reports(connection, [_AGENT])
    assert json.loads(report["body"])["status"] == "completed"
    assert options_seen[0].env["ANTHROPIC_API_KEY"] == "test-api-key"
    assert not options_seen[1].env.get("ANTHROPIC_API_KEY")
    assert options_seen[1].resume == ("conversation" if worked else None)


@pytest.mark.parametrize("moment", ["before_start", "after_failure", "while_restarting"])
def test_followup_around_a_credit_shortage_reaches_the_restarted_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    observe_stopping_subscriptions()
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=test-api-key\n")
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    clients: list[tuple[Any, FakeClaudeClient]] = []

    def followup() -> None:
        with agents_db.connect() as connection:
            agents_db.post(connection, _AGENT, "send", {"prompt": "追加の依頼"})

    def factory(options: Any) -> FakeClaudeClient:
        identifier = options.resume or f"conversation-{len(clients)}"
        if options.env.get("ANTHROPIC_API_KEY"):
            shortage = [SystemMessage(identifier), ResultMessage("Credit balance is too low", is_error=True)]
            client = FakeClaudeClient([list(shortage), list(shortage)])
        else:
            if moment == "while_restarting":
                followup()
            answers = [ResultMessage("状態: completed\n結果: 完了")]
            client = FakeClaudeClient([[SystemMessage(identifier), AssistantMessage("応答"), *answers] for _ in range(2)])
        clients.append((options, client))
        return client

    if moment == "after_failure":
        switchable = runner.Runner._switchable
        posted: list[bool] = []

        def observe(self: runner.Runner, session: Any) -> bool:
            found = switchable(self, session)
            if found and not posted:
                posted.append(True)
                followup()
            return found

        monkeypatch.setattr(runner.Runner, "_switchable", observe)
    _use_claude_client(monkeypatch, factory)
    _create(tmp_path)
    if moment == "before_start":
        followup()
    assert runner.run(_AGENT) == 0
    (_, failed), (restarted, client) = clients
    assert restarted.resume is None and not restarted.env.get("ANTHROPIC_API_KEY")
    assert not any("追加の依頼" in query for query in failed.queries)
    assert len(client.queries) == 2 and sum("追加の依頼" in query for query in client.queries) == 1
    with agents_db.connect() as connection:
        reports = agents_db.pending_reports(connection, [_AGENT])
    assert {json.loads(report["body"])["status"] for report in reports} == {"completed"}


_CALLER = {"environment": {}, "cwd": "/", "withheld": ["ANTHROPIC_API_KEY"], "required": ["ANTHROPIC_API_KEY"]}


@pytest.mark.parametrize(("engine", "refused"), [("claude", True), ("codex", False)])
def test_only_claude_conversations_need_the_claude_credentials(tmp_path: pathlib.Path, engine: str, refused: bool) -> None:
    _create(tmp_path, state="active", conv_id="conversation", caller=json.dumps(_CALLER), row=json.dumps({"engine": engine}))
    with agents_db.connect() as connection:
        without = runner.Runner(connection, _state(), "R1")
        assert (without._missing_credentials() is not None) is refused
        assert runner.Runner(connection, _state(), "R1", {"ANTHROPIC_API_KEY": "dummy"})._missing_credentials() is None


@pytest.mark.parametrize("kind", ["start", "replace"])
def test_opening_without_the_claude_credentials_is_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async def forbidden(*_arguments: Any, **_options: Any) -> None:
        pytest.fail("値がないまま会話を始めた")

    monkeypatch.setattr(runner_manager.RunnerManager, "start", forbidden)
    monkeypatch.setattr(runner_manager.RunnerManager, "start_handoff", forbidden)
    monkeypatch.setattr(runner.Runner, "_restore", lambda _self: None)
    message_id: int | None = _create(tmp_path, caller=json.dumps({**_CALLER, "cwd": str(tmp_path)}))
    with agents_db.connect() as connection:
        if kind == "replace":
            assert message_id is not None
            agents_db.update(connection, _AGENT, conv_id="previous", opening=message_id, resume={}, state="done")
            agents_db.answer(connection, message_id, {})
            message_id = agents_replacement.request_replacement(
                connection,
                _AGENT,
                {},
                owner_root="root",
                owner_writer="root.json",
                launcher=None,
                parent_id=None,
                caller=None,
                plugin_root="",
            )
        assert message_id is not None and runner.run(_AGENT) == 0
        response = json.loads(agents_db.message(connection, message_id)["response"])
    assert "ANTHROPIC_API_KEY" in response["error"]["message"]
    assert _state()["state"] == ("closed" if kind == "start" else "done")


@pytest.mark.usefixtures("subscription_only_backend")
def test_limited_conversation_is_handed_to_another_candidate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    limit_policies.use(monkeypatch, "claude", wait="never", continue_with="candidate")
    monkeypatch.setattr(configured_model, "has_other_pass1_candidate", lambda _session: True)
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    started: list[Any] = []

    def factory(options: Any) -> FakeClaudeClient:
        started.append(options)
        rejected = ResultMessage("API Error: 429", is_error=True, api_error_status=429)
        return FakeClaudeClient([[SystemMessage("conversation"), AssistantMessage("着手"), _limit("seven_day"), rejected]])

    _use_claude_client(monkeypatch, factory)
    _create(tmp_path)
    assert runner.run(_AGENT) == 0
    with agents_db.connect() as connection:
        (report,) = agents_db.pending_reports(connection, [_AGENT])
    body = json.loads(report["body"])
    assert body["status"] == "failed" and configured_model.is_handoff_error(body["error"]), body
    assert len(started) == 1


class _LateRefusal(DelayedUnavailableBackend):
    async def _fail_after_response(self, session: Any) -> None:
        await asyncio.sleep(0.05)
        await super()._fail_after_response(session)


class _CompletingBackend(FakeBackend):
    async def start(self, *args: Any, **kwargs: Any) -> Any:
        session = await super().start(*args, **kwargs)
        _complete(session, message="状態: completed\n結果: 完了")
        return session


class _UnclosableBackend(_CompletingBackend):
    async def close(self) -> None:
        await super().close()
        raise TimeoutError("停止タスクが期限内に終了しませんでした")


@pytest.mark.parametrize("stoppable", [True, False])
def test_finished_turn_survives_an_engine_that_is_slow_to_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stoppable: bool
) -> None:
    reclaimed: list[tuple[str | None, int, bool]] = []

    def stop_leftovers(run_id: str | None) -> list[str]:
        if run_id is None:
            return []
        with agents_db.connect() as connection:
            reports = len(agents_db.pending_reports(connection, [_AGENT]))
        reclaimed.append((run_id, reports, threading.current_thread() is threading.main_thread()))
        return [] if stoppable and len(reclaimed) == 1 else ["pid 1"]

    monkeypatch.setattr(runner, "stop_leftovers", stop_leftovers)
    monkeypatch.setattr(
        runner_manager.RunnerManager,
        "_backend",
        lambda self, engine: self._backends.setdefault(engine, _UnclosableBackend(self.sessions, engine)),
    )
    _create(tmp_path)
    assert runner.run(_AGENT) == (0 if stoppable else 1)
    with agents_db.connect() as connection:
        reports = [json.loads(report["body"]) for report in agents_db.pending_reports(connection, [_AGENT])]
        remaining = agents_db.runnable(connection, float("inf"))
    agent = _state()
    assert [(report["turn_seq"], report["status"]) for report in reports] == ([(1, "completed")] if stoppable else [])
    assert (agent["state"], agent["fail_count"], len(remaining)) == (("done", 0, 0) if stoppable else ("active", 1, 1))
    assert reclaimed[0][1:] == (0, False)
    if not stoppable:
        assert agent["run_id"] == reclaimed[0][0]


@pytest.mark.parametrize("status", [psutil.STATUS_DISK_SLEEP, psutil.STATUS_RUNNING])
def test_finished_turn_is_not_repeated_while_the_killed_engine_waits_in_the_kernel(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    engine = Mock(pid=-1)
    engine.name.return_value = "claude"
    engine.is_running.return_value = True
    engine.status.return_value = status
    monkeypatch.setattr(runner, "_marked_processes", lambda _run_id: [engine])
    reclaim = functools.partial(runner.process_tree.reclaim_processes, timeout=0.1)
    monkeypatch.setattr(runner.process_tree, "reclaim_processes", reclaim)
    monkeypatch.setattr(runner.process_tree, "KERNEL_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(
        runner_manager.RunnerManager,
        "_backend",
        lambda self, engine: self._backends.setdefault(engine, _UnclosableBackend(self.sessions, engine)),
    )
    _create(tmp_path)
    stopped = status == psutil.STATUS_DISK_SLEEP
    assert runner.run(_AGENT) == (0 if stopped else 1)
    engine.kill.assert_called()
    with agents_db.connect() as connection:
        reports = agents_db.pending_reports(connection, [_AGENT])
        remaining = agents_db.runnable(connection, float("inf"))
    agent = _state()
    assert (agent["state"], len(reports), len(remaining)) == (("done", 1, 0) if stopped else ("active", 0, 1))


def _refuse_the_first_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    limited = {"message": "上限", "codexErrorInfo": "usageLimitExceeded", "configuredModelChanged": True}
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)

    def backend(self: runner_manager.RunnerManager, engine: str) -> Any:
        backends: dict[str, Any] = self._backends
        if engine not in backends:
            backends[engine] = (
                _LateRefusal(self.sessions, engine, self._condition, error=limited)
                if engine == "codex"
                else _CompletingBackend(self.sessions, engine)
            )
        return backends[engine]

    monkeypatch.setattr(runner_manager.RunnerManager, "_backend", backend)


@pytest.mark.usefixtures("subscription_only_backend")
def test_first_turn_refused_before_any_work_moves_to_the_next_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_the_first_candidate(monkeypatch)
    message_id = _create(tmp_path, model_type="plan")
    assert runner.run(_AGENT) == 0
    with agents_db.connect() as connection:
        (report,) = agents_db.pending_reports(connection, [_AGENT])
        response = json.loads(agents_db.message(connection, message_id)["response"])
    body = json.loads(report["body"])
    assert response["status"] == "running" and response["engine"] == "codex", response
    assert (body["status"], body["engine"], body["agent_message"]) == ("completed", "claude", "状態: completed\n結果: 完了")
    assert [item["engine"] for item in body["excluded_candidates"]] == ["codex"]
    assert _state()["conv_id"] == "claude-session"


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("stop", [False, True])
def test_agent_stopped_just_before_the_switch_does_not_start_the_next_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    _refuse_the_first_candidate(monkeypatch)
    accept = runner.Runner._accept
    requests: list[int | None] = []

    def stopped_after_the_refusal(self: runner.Runner) -> None:
        if not requests and self.session is not None and self.session.result_available:
            assert self.switching is None
            requests.append(agents_db.post(self.connection, _AGENT, "interrupt", {"stop": stop}))
        accept(self)

    monkeypatch.setattr(runner.Runner, "_accept", stopped_after_the_refusal)
    _create(tmp_path, model_type="plan")
    assert runner.run(_AGENT) == 0
    with agents_db.connect() as connection:
        (request,) = requests
        assert request is not None
        assert json.loads(agents_db.message(connection, request)["response"])["status"] == "failed"
        assert agents_db.open_requests(connection, _AGENT) == []
    assert _state()["state"] == ("closed" if stop else "done") and _state()["conv_id"] == "codex-session"


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("timeout", [0, 0.01])
def test_agent_stopped_without_waiting_does_not_start_the_next_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, timeout: float
) -> None:
    _refuse_the_first_candidate(monkeypatch)
    monkeypatch.setattr(_LateRefusal, "interrupt", AsyncMock())
    interrupted = asyncio.Event()
    interrupt = runner_requests.RequestHandler._interrupt

    async def refused_after_the_interrupt(self: _LateRefusal, session: Any) -> None:
        await interrupted.wait()
        await DelayedUnavailableBackend._fail_after_response(self, session)

    async def interrupt_then_refuse(self: runner.Runner, *args: Any, **kwargs: Any) -> None:
        try:
            await interrupt(self, *args, **kwargs)
        finally:
            interrupted.set()

    monkeypatch.setattr(_LateRefusal, "_fail_after_response", refused_after_the_interrupt)
    monkeypatch.setattr(runner.Runner, "_interrupt", interrupt_then_refuse)
    accept = runner.Runner._accept
    requests: list[int | None] = []

    def stopped_before_the_refusal(self: runner.Runner) -> None:
        if not requests and self.session is not None and not self.session.result_available and not self._opening():
            self.session.turn_id = "turn-1"
            requests.append(agents_db.post(self.connection, _AGENT, "interrupt", {"timeout": timeout}))
        accept(self)

    monkeypatch.setattr(runner.Runner, "_accept", stopped_before_the_refusal)
    _create(tmp_path, model_type="plan")
    assert runner.run(_AGENT) == 0
    with agents_db.connect() as connection:
        (request,) = requests
        assert request is not None
        response = json.loads(agents_db.message(connection, request)["response"])
        if timeout == 0:
            assert response["status"] == "running"
        else:
            assert "kill timed out" in response["error"]["message"]
        (report,) = agents_db.pending_reports(connection, [_AGENT])
    assert json.loads(report["body"])["status"] == "failed"
    assert _state()["conv_id"] == "codex-session"


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("stop", [False, True])
def test_agent_can_be_stopped_before_the_next_candidate_opens(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    _refuse_the_first_candidate(monkeypatch)
    switch = runner.Runner._switch
    requests: list[int | None] = []

    async def stopped_before_opening(self: runner.Runner, session: Any) -> None:
        requests.append(agents_db.post(self.connection, _AGENT, "interrupt", {"stop": stop}))
        await self.stopped.wait()
        await switch(self, session)

    monkeypatch.setattr(runner.Runner, "_switch", stopped_before_opening)
    _create(tmp_path, model_type="plan")
    assert runner.run(_AGENT) == 0
    with agents_db.connect() as connection:
        (request,) = requests
        assert request is not None
        assert json.loads(agents_db.message(connection, request)["response"])["status"] == "failed"
        assert agents_db.open_requests(connection, _AGENT) == []
    assert _state()["state"] == ("closed" if stop else "done") and _state()["conv_id"] == "codex-session"
