"""runnerで動く担当の交代と、交代や再開の前後で課金先が変わらないことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    caller_credentials,
    mcp_tools,
    runner,
    runner_client,
    session_handoff,
    state,
    steward,
)
from agent_toolkit._atk import lane_records, lane_workers
from agent_toolkit._atk.loop import orchestrator_identity
from agent_toolkit._common import (
    agents_db,
    delivery_class,
    effort,
    runtime_environment,
    task_documents,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Legacy, Place, conversation, ended, start_agent, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_handoff_replaces_the_conversation_and_keeps_the_agent(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    async with conversation(tmp_path, monkeypatch):
        started = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        with pytest.raises(ActionableError, match="実行中"):
            await mcp_tools.start(handoff_from=agent_id)
        place.release.set()
        await ended(agent_id)
        before = (await mcp_tools.show_session(agent_id, verbose=True))["conversation_id"]
        for _ in range(2):
            successor = await mcp_tools.start(handoff_from=agent_id, prompt="残りの工程")
            assert successor["session_id"] == agent_id and successor["cwd"] == str(caller)
            await ended(agent_id)
            # 会話を再開した後も、起動の時に認めたモデルの指定で交代できる。  # pyfltr: allow-comment
            await mcp_tools.send_message(agent_id, "追加の指示")
            await ended(agent_id)
        assert agents_db.seat(before) == agent_id and len(agents_db.same_worker(before)) >= 2
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and all(f"依頼{number}件" in out for number in range(1, 6)), out
    assert "残りの工程" in place.prompts[-2] and "前任からの引き継ぎ" in place.prompts[-2]


def _conversation_state(agent_id: str) -> tuple[Any, ...]:
    with agents_db.connect() as connection:
        selected = agents_db.agent(connection, agent_id)
        assert selected is not None
        return tuple(selected[name] for name in ("state", "conv_id", "resume", "row"))


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["failed", "killed"])
async def test_agent_whose_process_stopped_can_be_handed_off(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ending: str,
) -> None:
    """続けて失敗したか、落ちている間に中断した担当も、終わった担当として交代と追送ができる。  pyfltr: allow-comment"""
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, _message_id: True)
    async with conversation(tmp_path, monkeypatch):
        started = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        place.crashes = True
        await ended(agent_id)
        if ending == "failed":
            while _conversation_state(agent_id)[0] != "done":
                place.ensure()
                await ended(agent_id)
        place.crashes = False
        if ending == "killed":
            assert (await mcp_tools.kill(agent_id))["status"] == "interrupted"
            await ended(agent_id)
        place.release.set()
        started_before = len(place.prompts)
        successor = await mcp_tools.start(handoff_from=agent_id, prompt="残りの工程")
        assert successor["session_id"] == agent_id and "残りの工程" in place.prompts[started_before]
        await ended(agent_id)
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and all(f"依頼{number}件" in out for number in (started_before + 1, started_before + 2)), out


@pytest.mark.asyncio
async def test_result_after_a_failed_agent_is_continued_is_delivered(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(runner.Runner, "_recorded", lambda _self, _message_id: True)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy()))["session_id"]
        place.crashes = True
        await ended(agent_id)
        while _conversation_state(agent_id)[0] != "done":
            place.ensure()
            await ended(agent_id)
        place.crashes = False
        place.release.set()
        await mcp_tools.send_message(agent_id, "続けて")
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and "続けて" in place.prompts[-1] and f"依頼{len(place.prompts)}件" in out, out


@pytest.mark.asyncio
async def test_failed_handoff_returns_to_the_previous_conversation(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """会話を始めた候補が枠切れになり、次の候補も始められない交代は、失敗と返した後で動かない。  pyfltr: allow-comment"""
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    unavailable: set[str] = {"claude-session-2"}
    monkeypatch.setattr(
        runner.RunnerManager,
        "_unavailable_reason",
        lambda _self, session: "usage limit" if session.session_id in unavailable else None,
    )
    async with conversation(tmp_path, monkeypatch):
        agent_id = (
            await mcp_tools.start(
                str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
            )
        )["session_id"]
        await ended(agent_id)
        before = _conversation_state(agent_id)
        place.missing = {"opencode"}
        with pytest.raises(ActionableError):
            await mcp_tools.start(
                handoff_from=agent_id, model_type=f"{HAIKU},opencode:test/model", model_override="user_instruction"
            )
        await ended(agent_id)
        assert _conversation_state(agent_id) == before and len(place.prompts) == 2
        with agents_db.connect() as connection:
            assert agents_db.runnable(connection, float("inf")) == []
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        assert _conversation_state(agent_id)[1] == before[1]
        assert (await mcp_tools.start(handoff_from=agent_id))["session_id"] == agent_id
        await ended(agent_id)


@pytest.mark.asyncio
async def test_handoff_starts_without_a_steward_that_knows_it(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """更新の前から残る常駐は、交代の依頼を持つ担当を始めない。  pyfltr: allow-comment"""
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        started = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        await ended(agent_id)
        place.takes = False
        assert (await mcp_tools.start(handoff_from=agent_id))["session_id"] == agent_id
        await ended(agent_id)


@pytest.mark.asyncio
async def test_new_assignment_asks_for_a_handoff_of_the_same_agent(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        agent_id = (await mcp_tools.start(str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU))["session_id"]
        await ended(agent_id)
        reply = await mcp_tools.send_message(agent_id, "別の仕事", new_assignment=True)
        await ended(agent_id)
    assert reply["delivery"] == "reply_handoff_required" and reply["handoff_from"] == agent_id
    assert len(place.prompts) == 1, "交代を求めた追送を、前の会話へ渡した"


@pytest.mark.asyncio
async def test_lane_has_one_worker_until_it_ends_and_its_successor_may_take_over(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda predecessor, **_options: predecessor.prompt)
    path = lane_records.record_directory(str(tmp_path), "develop") / "lane-01.json"
    path.parent.mkdir(parents=True)
    record = {"lane": "lane-01", "worktree": str(caller), "record_path": str(path), "lane_started_at": agents_db.now()}
    path.write_text(json.dumps(record), encoding="utf-8")
    header = task_documents.task_prompt_header(pathlib.Path("/plugin/exec.subagent.md"))
    prompt = f"{header}\n担当種別: レーン担当\n所有登録: {path}"
    lane = lane_workers.Lane(path, record)

    async with conversation(tmp_path, monkeypatch) as (manager, _backend):

        async def start() -> Any:
            override = "モデル設定の上書き: 工程=delegate; 指定値=claude:haiku/low; 区分=user_instruction。"
            with state.MODEL_OVERRIDE_RECORD.set(override):
                return await runner_client.start(
                    manager, "delegate", prompt, str(caller), label=None, model_type=HAIKU, legacy=Legacy()
                )

        worker = (await start())["session_id"]
        assert lane_workers.is_working(lane)
        with pytest.raises(ActionableError, match=f"session_id={worker}"):
            await start()
        assert len(place.prompts) == 1, "同じレーンで2人目を始めた"
        place.release.set()
        await ended(worker)
        assert not lane_workers.is_working(lane)
        assert (await mcp_tools.start(handoff_from=worker))["session_id"] == worker
        await ended(worker)
    assert len(place.prompts) == 2


@pytest.mark.asyncio
async def test_agent_never_changes_who_pays_after_its_process_stops(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_toolkit._agents_server.conversation_inputs.recorded", lambda *_arguments: True)
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)
    seen: list[str | None] = []
    created = runner.Runner.__init__

    def record(self: runner.Runner, *arguments: Any) -> None:
        created(self, *arguments)
        seen.append(self.caller.environment.get("ANTHROPIC_API_KEY"))

    monkeypatch.setattr(runner.Runner, "__init__", record)
    place.crashes = True
    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value") as (manager, _backend):
        legacy = Legacy()
        agent_id = (await start_agent(manager, caller, legacy))["session_id"]
        assert agents_db.is_agent_id(agent_id) and legacy.calls == 0
        await ended(agent_id)
        place.crashes = False
        place.release.set()
        place.ensure()
        await until(lambda: (agents_db.read(agent_id) or {})["status"] == "failed")
        await ended(agent_id)
        place.skips_backoff = False
        assert len(place.prompts) == 1, "値のない再開で会話を動かした"
        with agents_db.connect() as connection:
            (report,) = agents_db.pending_reports(connection, [agent_id])
            assert "ANTHROPIC_API_KEY" in json.loads(report["body"])["error"]["message"]
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
    assert seen == ["dummy-value", None, "dummy-value"] and len(place.prompts) == 2
    async with conversation(tmp_path, monkeypatch):
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY") as refused:
            await mcp_tools.send_message(agent_id, "値を持たないセッションから続ける")
        assert delivery_class.classify(refused.value) == delivery_class.REJECTED
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY"):
            await _start_child(manager, caller, agent_id)
        # 中断と破棄は会話を動かさないため、値がなくても受け付ける。  # pyfltr: allow-comment
        await runner_client.stop(agent_id)
    assert len(place.prompts) == 2
    with agents_db.connect() as connection:
        assert "dummy-value" not in "".join(connection.iterdump())


async def _start_child(manager: Any, cwd: pathlib.Path, parent: str) -> None:
    caller = runtime_environment.current()
    assert caller is not None
    environment = {**caller.environment, agents_db.AGENT_ENV: parent}
    with runtime_environment.bind(runtime_environment.CallerContext(environment, caller.cwd)):
        await start_agent(manager, cwd, Legacy())


@pytest.mark.asyncio
async def test_credentials_reach_the_runner_without_being_stored(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """常駐が先に値なしで始めず、起動と、終わった担当の段の変更と追送のどれでも、頼んだ側の値が届く。  pyfltr: allow-comment"""
    seen: list[str | None] = []
    direct: list[threading.Thread] = []

    def spawn(module: str, agent_id: str, *, plugin_root: pathlib.Path, withheld: dict[str, str]) -> None:
        assert module == "runner" and (plugin_root / "agent_toolkit").is_dir()
        with agents_db.connect() as connection:
            assert agents_db.runnable(connection, time.time()) == [], "常駐も同じ担当を始める"
            # 段の変更は、頼んだ側だけが始める。  # pyfltr: allow-comment
            waiting = [row for row in agents_db.open_requests(connection, agent_id) if row["kind"] != "effort"]
            assert len(agents_db.runnable(connection, time.time() + runner_client.DIRECT_SECONDS)) == len(waiting)
        direct.append(threading.Thread(target=runner.run, args=(agent_id, withheld)))
        direct[-1].start()

    created = runner.Runner.__init__

    def record(self: runner.Runner, *arguments: Any) -> None:
        created(self, *arguments)
        seen.append(self.caller.environment.get("SERVICE_API_KEY"))

    monkeypatch.setattr(runner.Runner, "__init__", record)
    monkeypatch.setattr(steward, "spawn", spawn)
    place.takes = False
    place.release.set()
    async with conversation(tmp_path, monkeypatch, SERVICE_API_KEY="dummy-value"):
        started = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        await asyncio.to_thread(direct[0].join)
        monkeypatch.setattr(effort, "cli_levels", lambda *_arguments: ("low", "medium"))
        launcher = {"CLAUDE_CODE_SESSION_ID": "root-session", "SERVICE_API_KEY": "dummy-value"}
        assert "error" not in await runner_client.change_effort(agent_id, "up", launcher)
        await asyncio.to_thread(direct[1].join)
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await asyncio.to_thread(direct[2].join)
    assert seen == ["dummy-value"] * 3
    with agents_db.connect() as connection:
        assert "dummy-value" not in "".join(connection.iterdump())


@pytest.mark.asyncio
async def test_send_asks_for_a_handoff_when_the_preferred_candidate_recovered(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    monkeypatch.setattr(runner.RunnerManager, "_preferred_candidate_recovered", AsyncMock(return_value=True))
    work = tmp_path / "work"
    work.mkdir()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_agent(manager, work, Legacy()))["session_id"]
        await ended(agent_id)
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_handoff_required"
        await ended(agent_id)
        monkeypatch.setattr(runner.RunnerManager, "_preferred_candidate_recovered", AsyncMock(return_value=False))
        work.rmdir()
        with pytest.raises(ActionableError) as refused:
            await mcp_tools.send_message(agent_id, "まだ続けて")
    assert refused.value.next_action is not None and "handoff_from" in refused.value.next_action


@pytest.mark.asyncio
async def test_handoff_never_changes_who_pays(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)
    place.skips_backoff = False
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()

    def saved(agent_id: str) -> str:
        with agents_db.connect() as connection:
            selected = agents_db.agent(connection, agent_id)
            assert selected is not None
            return selected["caller"]

    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value") as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy()))["session_id"]
        await ended(agent_id)
        before = saved(agent_id)
        place.start_error = RuntimeError("始められない")
        with pytest.raises(ActionableError):
            await mcp_tools.start(handoff_from=agent_id)
        place.start_error = None
        await ended(agent_id)
        assert saved(agent_id) == before
    started = len(place.prompts)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY"):
            await mcp_tools.start(handoff_from=agent_id)
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY"):
            await mcp_tools.send_message(agent_id, "値を持たないセッションから続ける")
        monkeypatch.setattr(orchestrator_identity, "supervisor_of_agent", lambda _agent: "supervisor")
        with pytest.raises(ActionableError, match="ANTHROPIC_API_KEY"):
            await _start_child(manager, caller, agent_id)
    assert saved(agent_id) == before and len(place.prompts) == started


@pytest.mark.asyncio
async def test_send_that_meets_the_end_of_the_agent_keeps_who_pays(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)
    place.skips_backoff = False
    closing, proceed = threading.Event(), threading.Event()
    close = runner.RunnerManager.close

    async def slow_close(self: runner.RunnerManager) -> None:
        closing.set()
        await asyncio.to_thread(proceed.wait)
        await close(self)

    monkeypatch.setattr(runner.RunnerManager, "close", slow_close)
    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value") as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy()))["session_id"]
        place.release.set()
        await asyncio.to_thread(closing.wait)
        sending = asyncio.create_task(mcp_tools.send_message(agent_id, "続けて"))
        with agents_db.connect() as connection:
            await until(lambda: agents_db.open_requests(connection, agent_id))
        proceed.set()
        assert (await sending)["delivery"] == "reply_started"
        await ended(agent_id)
    assert len(place.prompts) == 2


@pytest.mark.asyncio
async def test_send_during_a_failed_handoff_continues_with_the_previous_credentials(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """交代を頼んだ側の値を、戻した前の会話の続きに使わない。  pyfltr: allow-comment"""
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)
    place.skips_backoff = False
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    paid: list[str | None] = []
    resume = runner.RunnerManager.send_message

    async def record(self: runner.RunnerManager, *arguments: Any, **options: Any) -> Any:
        paid.append(runtime_environment.environment().get("ANTHROPIC_API_KEY"))
        return await resume(self, *arguments, **options)

    async def refuse(self: runner.RunnerManager, *_arguments: Any, **_options: Any) -> Any:
        with agents_db.connect() as connection:
            assert agents_db.post(connection, agent_id, "send", {"prompt": "続けて"}) is not None
        raise RuntimeError("始められない")

    monkeypatch.setattr(runner.RunnerManager, "send_message", record)
    monkeypatch.setattr(runner.RunnerManager, "start_handoff", refuse)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy()))["session_id"]
        await ended(agent_id)
    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value"):
        with pytest.raises(ActionableError):
            await mcp_tools.start(handoff_from=agent_id)
        await ended(agent_id)
        place.ensure()
        await until(lambda: len(place.prompts) == 2)
        await ended(agent_id)
    assert paid == [None]
