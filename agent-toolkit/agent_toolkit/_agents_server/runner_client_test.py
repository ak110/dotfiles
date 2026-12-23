"""runnerで動く担当を、起動した側の操作だけで起動・追送・中断・破棄し、結果を受け取る。

常駐とプロセスの分離は、同じプロセスのスレッドで動かすrunnerに、モデルのCLIは代役に置き換える。
pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    mcp_tools,
    runner,
    runner_client,
    runner_wait,
    steward,
    turn_state,
)
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._common import (
    agents_db,
    delegated_session,
    delivery_class,
    message_format,
    session_registry,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Legacy, Place, conversation, ended, start_agent
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")
_original_starts_legacy = runner_client._starts_legacy


@pytest.mark.asyncio
async def test_start_followup_wait_and_stop(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with conversation(tmp_path, monkeypatch) as (_manager, backend):
        started = await mcp_tools.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU, label="調べ")
        agent_id = started["session_id"]
        assert agents_db.is_agent_id(agent_id) and started["root_session_id"] == "root-session"
        assert backend.prompts == [], "今の側でも起動した"
        assert session_registry.resolve(agent_id).phase is session_registry.Phase.RUNNING
        assert [row["session_id"] for row in (await mcp_tools.list_sessions())["sessions"]] == [agent_id]
        assert (await mcp_tools.show_session(agent_id))["label"] == "調べ"

        place.release.set()
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and agent_id in out and "依頼1件" in out, out
        request = message_format.delegation_delivery_body(place.prompts[0])
        assert request is not None and _REQUEST in request and "<!-- atk m" not in request, "起動の依頼として読めない"
        assert session_registry.resolve(agent_id).phase is session_registry.Phase.ENDED

        # 終わった担当への追送は、別のrunnerが同じ会話を再開して答える。  pyfltr: allow-comment
        reply = await mcp_tools.send_message(agent_id, "追加: 書き込み順も調べる", delivery_id="d1")
        assert reply["delivery"] == "reply_started", reply
        assert "previous_result" not in reply
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼2件" in out and "依頼1件" not in out, out
        assert (await mcp_tools.show_session(agent_id, delivery_id="d1"))["delivery"] == {"status": "accepted"}

        assert await runner_client.stop(agent_id) == {}
        with pytest.raises(ActionableError, match="stopped"):
            await mcp_tools.send_message(agent_id, "まだ続ける")
        assert len(place.prompts) == 2
        assert (await mcp_tools.list_sessions(include_terminated=True))["sessions"] == []


@pytest.mark.asyncio
async def test_kill_returns_to_the_caller_and_the_agent_can_continue(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch):
        agent_id = (await mcp_tools.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU))["session_id"]
        with pytest.raises(ActionableError, match="running turn"):
            await runner_client.stop(agent_id)
        assert (await mcp_tools.kill(agent_id))["status"] == "interrupted"
        await ended(agent_id)
        assert runner_wait.targets("root-session", "root.json", None) == [], "中断した側へ返した結果をもう一度届ける"

        place.release.set()
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        assert runner_wait.targets("root-session", "root.json", None) == [agent_id]


@pytest.mark.asyncio
async def test_start_nobody_takes_is_withdrawn_and_runs_on_the_current_side(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.takes = False
    monkeypatch.setattr(runner_client, "TAKE_SECONDS", 0.05)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        legacy = Legacy()
        assert await start_agent(manager, caller, legacy) == legacy.response
    with agents_db.connect() as connection:
        (row,) = connection.execute("SELECT id, state FROM agents").fetchall()
    assert row["state"] == "closed"
    assert runner.run(row["id"]) == 0
    assert place.prompts == [], "取り下げた起動をrunnerも実行した"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "model_type", "setting"),
    [
        pytest.param({"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, HAIKU, None, id="delegated-caller"),
        pytest.param({}, HAIKU, "legacy", id="setting"),
    ],
)
async def test_start_outside_the_new_side_uses_the_current_side(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str],
    model_type: str,
    setting: str | None,
) -> None:
    if setting is not None:
        with agents_db.connect() as connection:
            agents_db.set_setting(connection, runner_client.NEW_STARTS, setting)
        monkeypatch.setattr(runner_client, "_starts_legacy", _original_starts_legacy)
    async with conversation(tmp_path, monkeypatch, **environment) as (manager, _backend):
        legacy = Legacy()
        assert await start_agent(manager, caller, legacy, model_type) == legacy.response
    assert agents_db.rows() == [] and place.prompts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("starter", ["supervisor", "new-orchestrator", "orchestrator-command"])
async def test_process_loop_agents_belong_to_the_supervisor(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, starter: str
) -> None:
    """オーケストレーターが始めた担当も、交代で宛先が変わらないようスーパーバイザーに属す。  pyfltr: allow-comment"""
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(json.dumps({"supervisor_id": "root-session"}), encoding="utf-8")
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        orchestrator = await start_agent(manager, caller, Legacy(), "orchestrate")
    environment = {
        "supervisor": {},
        "new-orchestrator": {agents_db.AGENT_ENV: orchestrator["session_id"], "AGENT_TOOLKIT_DELEGATED_SESSION": "1"},
        "orchestrator-command": {
            delegated_session.RERUN_CALLER: orchestrator["session_id"],
            "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
            # 従量課金の接続で動くオーケストレーターの環境には、その接続の鍵がある。  # pyfltr: allow-comment
            "ANTHROPIC_API_KEY": "dummy-connection-key",
        },
    }[starter]
    async with conversation(tmp_path, monkeypatch, **environment) as (manager, _backend):
        started = await start_agent(manager, caller, Legacy())
        assert started["session_id"] in {row["session_id"] for row in runner_client.listed(manager, True)}
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, started["session_id"])
    assert agent is not None
    assert (agent["owner_root"], agent["owner_writer"]) == ("root-session", "root.json")
    assert (agent["launcher"], agent["parent_id"]) == ("root-session", None)
    assert "dummy-connection-key" not in agent["caller"]
    starter_id = json.loads(agent["caller"])["environment"].get(delegated_session.RERUN_CALLER)
    assert starter_id == (None if starter == "supervisor" else orchestrator["session_id"])


@pytest.mark.asyncio
async def test_failed_start_is_reported_without_a_second_attempt(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.start_error = RuntimeError("起動の失敗")
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        legacy = Legacy()
        with pytest.raises(ActionableError, match="起動の失敗"):
            await start_agent(manager, caller, legacy)
        assert legacy.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "agy", "opencode"])
async def test_every_engine_runs_and_continues_on_the_new_side(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        started = await start_agent(manager, caller, Legacy(), f"{engine}:gpt-test/medium")
        agent_id = started["session_id"]
        assert agents_db.is_agent_id(agent_id) and started["engine"] == engine
        await ended(agent_id)
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_started"
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼1件" in out and "依頼2件" in out, out


@pytest.mark.asyncio
async def test_next_candidate_may_use_another_engine(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.missing = {"agy"}
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        started = await start_agent(manager, caller, Legacy(), f"agy:gemini-test/low,{HAIKU}")
        assert started["engine"] == "claude"


@pytest.mark.asyncio
async def test_agent_waiting_for_its_child_continues_and_returns_only_the_last_reply(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """子の起動をエンジンの出力から読めなくても、DBの親子の対応から子を待つ。  pyfltr: allow-comment"""
    place.waits_for_child = True
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        parent = (await start_agent(manager, caller, Legacy(), "opencode:test/model"))["session_id"]
        child: dict[str, Any] = {
            "agent_id": "a2-child",
            "owner_root": "root-session",
            "owner_writer": "other.json",
            "launcher": None,
            "parent_id": parent,
            "cwd": str(caller),
            "caller": {},
            "plugin_root": "",
            "launch": {},
            "row": {"turn_seq": 1, "status": "running", "label": "子"},
        }
        with agents_db.connect() as connection:
            place.takes = False
            request = agents_db.create(connection, **child)
            await asyncio.sleep(0.1)
            place.release.set()
            await asyncio.sleep(0.1)
            assert agents_db.read(parent)["status"] == "running" and agents_db.pending_reports(connection, [parent]) == []  # ty: ignore[not-subscriptable]
            assert runner_wait.targets("root-session", "root.json", None, parent=parent) == ["a2-child"]
            agents_db.answer(connection, request, {})
            agents_db.finish_turn(connection, "a2-child", turn_seq=1, row=child["row"], result={"status": "completed"})
        await ended(parent)
        assert len(place.prompts) == 2 and "a2-child" in place.prompts[1]
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼2件" in out and "依頼1件" not in out, out


@pytest.mark.asyncio
async def test_send_to_a_busy_engine_is_answered_at_once_and_delivered_next(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy(), "agy:gemini-test/low"))["session_id"]
        assert (await mcp_tools.send_message(agent_id, "追加", delivery_id="d"))["delivery"] == "queued"
        assert len(place.prompts) == 1
        place.release.set()
        await ended(agent_id)
        assert len(place.prompts) == 2 and "追加" in place.prompts[1]
        assert (await mcp_tools.show_session(agent_id, delivery_id="d"))["delivery"] == {"status": "accepted"}


@pytest.mark.asyncio
async def test_runner_agent_starts_only_children_of_the_new_side(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch, **{agents_db.AGENT_ENV: "a2-parent"}) as (manager, backend):
        writer = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="write", model_type=HAIKU, model_override="user_instruction"
        )
        legacy = Legacy()
        child = await start_agent(manager, caller, legacy)
        assert legacy.calls == 0 and backend.prompts == []
        with agents_db.connect() as connection:
            children = [row["id"] for row in agents_db.children(connection, "a2-parent")]
        assert children == [writer["session_id"], child["session_id"]]


@pytest.mark.asyncio
async def test_contract_change_reaches_the_agent_and_its_record(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    request = "## 目的\n\n原稿を整える。\n\n## 完遂事項\n\n- 担当A: 書式確認\n\n## 守る制約\n\n- 公開しない。"
    async with conversation(tmp_path, monkeypatch):
        agent_id = (await mcp_tools.start(str(caller), prompt=request, mode="explore", model_type=HAIKU))["session_id"]
        await ended(agent_id)
        contract = delegated_session.prompt_own_request_path(agents_db.launched()[0].prompt, managed_temp.temp_root_path())
        assert contract is not None
        reply = await mcp_tools.send_message(agent_id, "担当Bへ訂正する。", contract_changes={"担当A": "担当B"})
        await ended(agent_id)
    assert not reply.get("warnings"), reply
    assert "work-contract-update" in place.prompts[-1] and "担当Bへ訂正する。" in place.prompts[-1]
    assert "- 担当B: 書式確認" in contract.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_unanswered_send_is_kept_once(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, place: Place) -> None:
    del place
    monkeypatch.setattr(steward, "ensure", lambda: None)
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id="a2-busy",
            owner_root="root-session",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            cwd=str(tmp_path),
            caller={},
            plugin_root="",
            launch={},
            row={"turn_seq": 1, "status": "running", "prompt": _REQUEST},
        )
    for _ in range(2):
        reply = await runner_client.send("a2-busy", {"prompt": "続けて"}, timeout=0, delivery_id="same")
        assert reply["delivery"] == "reply_queued"
    with agents_db.connect() as connection:
        assert [row["kind"] for row in agents_db.open_requests(connection, "a2-busy")] == ["start", "send"]
    with pytest.raises(ActionableError, match="unknown session"):
        await runner_client.send("a2-none", {"prompt": "続けて"}, timeout=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["agy", "opencode"])
async def test_queued_send_keeps_the_result_of_the_turn_before_it(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
) -> None:
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy(), f"{engine}:test/low"))["session_id"]
        assert (await mcp_tools.send_message(agent_id, "追加"))["delivery"] == "queued"
        place.release.set()
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and out.count("依頼1件") == 1 and out.count("依頼2件") == 1, out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "resends"),
    [
        (delivery_class.mark(ActionableError("起動できない", next_action="送り直す"), delivery_class.RESENDABLE), True),
        (RuntimeError("起動できない"), False),
        ({"delivery": "reply_failed", "error": {"message": "起動できない"}}, True),
        ({"delivery": "reply_ambiguous", "error": {"message": "起動できない"}}, False),
    ],
    ids=["resendable", "undetermined", "failed", "ambiguous"],
)
async def test_queued_send_that_cannot_be_delivered_is_reported_by_the_wait(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception | dict[str, Any],
    resends: bool,
) -> None:
    async def refuse(*_arguments: Any, **_options: Any) -> dict[str, Any]:
        if isinstance(failure, Exception):
            raise failure
        return dict(failure)

    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy(), "agy:test/low"))["session_id"]
        assert (await mcp_tools.send_message(agent_id, "追加の本文"))["delivery"] == "queued"
        monkeypatch.setattr(runner.RunnerManager, "send_message", refuse)
        place.release.set()
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼1件" in out, out
        assert "起動できない" in out and "追加の本文" in out, out
        assert ("送り直す" in out, "送り直さない" in out) == (resends, not resends), out


@pytest.mark.asyncio
async def test_send_answered_by_the_time_limit_is_reported_when_it_fails_later(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy()))["session_id"]
        await ended(agent_id)
        monkeypatch.setattr(runner.RunnerManager, "send_message", AsyncMock(side_effect=RuntimeError("起動できない")))
        place.takes = False
        assert (await mcp_tools.send_message(agent_id, "追加の本文", timeout=0.1))["delivery"] == "reply_queued"
        place.takes = True
        place.ensure()
        for thread in place.threads:
            await asyncio.to_thread(thread.join)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "起動できない" in out and "追加の本文" in out, out


@pytest.mark.asyncio
async def test_send_while_waiting_for_a_child_does_not_report_the_waiting_reply(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = {
        "status": "completed",
        "agent_message": "待機中: a2-child",
        "error": {turn_state.HELD_RESULT_FINALIZED_KEY: True},
    }
    send = runner.RunnerManager.send_message
    previous = [waiting, {"status": "completed", "agent_message": "渡す間に終わった返答"}]

    async def deliver(self: runner.RunnerManager, session_id: str, prompt: str, **options: Any) -> Any:
        return {**await send(self, session_id, prompt, **options), "previous_result": previous.pop(0)}

    monkeypatch.setattr(runner.RunnerManager, "send_message", deliver)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await start_agent(manager, caller, Legacy()))["session_id"]
        for body in ("途中の追加", "次の追加"):
            await mcp_tools.send_message(agent_id, body)
        place.release.set()
        await ended(agent_id)
        with agents_db.connect() as connection:
            reports = agents_db.pending_reports(connection, [agent_id])
    messages = [json.loads(report["body"])["agent_message"] for report in reports]
    assert "待機中: a2-child" not in messages and "渡す間に終わった返答" in messages, messages
