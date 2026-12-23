"""runnerで動く担当を、起動した側の操作だけで起動・追送・中断・破棄し、結果を受け取る。

常駐とプロセスの分離は、同じプロセスのスレッドで動かすrunnerに、モデルのCLIは代役に置き換える。
pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import functools
import json
import pathlib
import threading
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    admission,
    caller_credentials,
    mcp_tools,
    runner,
    runner_client,
    runner_wait,
    session_handoff,
    state,
    steward,
    turn_state,
)
from agent_toolkit._atk import lane_records, lane_workers, managed_temp
from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._common import (
    agents_db,
    delegated_session,
    delivery_class,
    effort,
    message_format,
    runtime_environment,
    session_registry,
    task_documents,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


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
        legacy = _Legacy()
        assert await _start(manager, caller, legacy) == legacy.response
    with agents_db.connect() as connection:
        (row,) = connection.execute("SELECT id, state FROM agents").fetchall()
    assert row["state"] == "closed"
    assert runner.run(row["id"]) == 0
    assert place.prompts == [], "取り下げた起動をrunnerも実行した"


class _Legacy:
    def __init__(self) -> None:
        self.calls = 0
        self.response = {"session_id": "current-side"}

    async def __call__(self) -> Any:
        self.calls += 1
        return self.response


async def _start(manager: Any, cwd: pathlib.Path, legacy: _Legacy, model_type: str = HAIKU) -> Any:
    return await runner_client.start(
        manager, "explore", _REQUEST, str(cwd), label=None, model_type=model_type, legacy=functools.partial(legacy)
    )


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
        legacy = _Legacy()
        assert await _start(manager, caller, legacy, model_type) == legacy.response
    assert agents_db.rows() == [] and place.prompts == []


_original_starts_legacy = runner_client._starts_legacy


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
        orchestrator = await _start(manager, caller, _Legacy(), "orchestrate")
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
        started = await _start(manager, caller, _Legacy())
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
        legacy = _Legacy()
        with pytest.raises(ActionableError, match="起動の失敗"):
            await _start(manager, caller, legacy)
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
        started = await _start(manager, caller, _Legacy(), f"{engine}:gpt-test/medium")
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
        started = await _start(manager, caller, _Legacy(), f"agy:gemini-test/low,{HAIKU}")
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
        parent = (await _start(manager, caller, _Legacy(), "opencode:test/model"))["session_id"]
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
        agent_id = (await _start(manager, caller, _Legacy(), "agy:gemini-test/low"))["session_id"]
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
        legacy = _Legacy()
        child = await _start(manager, caller, legacy)
        assert legacy.calls == 0 and backend.prompts == []
        with agents_db.connect() as connection:
            children = [row["id"] for row in agents_db.children(connection, "a2-parent")]
        assert children == [writer["session_id"], child["session_id"]]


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
        agent_id = (await _start(manager, caller, _Legacy()))["session_id"]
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
                    manager, "delegate", prompt, str(caller), label=None, model_type=HAIKU, legacy=_Legacy()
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
@pytest.mark.parametrize("while_creating", [True, False])
async def test_cancelled_start_closes_the_agent(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, while_creating: bool
) -> None:
    place.takes = False
    created = threading.Event()
    waiting = threading.Event()
    create = runner_client._create

    def slow_create(*arguments: Any, **values: Any) -> int:
        message_id = create(*arguments, **values)
        created.set()
        if while_creating:
            waiting.wait()
        return message_id

    monkeypatch.setattr(runner_client, "_create", slow_create)
    monkeypatch.setattr(steward, "ensure", lambda: None if while_creating else waiting.set())
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        task = asyncio.create_task(_start(manager, caller, _Legacy()))
        await until(created.is_set if while_creating else waiting.is_set)
        task.cancel()
        await asyncio.sleep(0)
        waiting.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        (row,) = agents_db.rows()
        assert await asyncio.to_thread(runner.run, row["session_id"]) == 0
    assert agents_db.rows() == [] and place.prompts == []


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
@pytest.mark.parametrize("stop", [False, True])
async def test_start_stopped_while_waiting_for_admission_is_not_restarted(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "試験"))
    monkeypatch.setattr(admission, "observe", lambda *_args, **_kwargs: admission.Observation(1, 0, 0))
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.01)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        legacy = _Legacy()
        task = asyncio.create_task(_start(manager, caller, legacy))
        await until(lambda: list(admission.admission_directory(None).glob("*.json")))
        (row,) = agents_db.rows()
        assert (await mcp_tools.kill(row["session_id"], stop=stop))["status"] == "interrupted"
        with pytest.raises(ActionableError, match="中断された"):
            await task
    assert legacy.calls == 0 and place.prompts == [] and agents_db.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_send_waits_for_a_seat_longer_than_its_timeout(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    """起動枠を待つ間は追送を打ち切らず、待つ間に止めた時だけ届けない。  pyfltr: allow-comment"""
    limit = 2.0
    send = runner.RunnerManager.send_message
    monkeypatch.setattr(runner.RunnerManager, "send_message", functools.partialmethod(send, timeout=limit))
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(1, "試験"))
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.01)
    working = 0
    monkeypatch.setattr(admission, "observe", lambda *_args, **_kwargs: admission.Observation(working, 0, 0))
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await _start(manager, caller, _Legacy()))["session_id"]
        await ended(agent_id)
        working = 1
        sending = asyncio.create_task(mcp_tools.send_message(agent_id, "続けて"))
        await until(lambda: list(admission.admission_directory(None).glob("*.json")))
        if stop:
            assert (await mcp_tools.kill(agent_id))["status"] == "completed"
            with pytest.raises(ActionableError, match="message was not delivered"):
                await sending
        else:
            await asyncio.sleep(limit + 0.5)
            assert not sending.done(), "起動枠を待つ間に打ち切った"
            working = 0
            assert (await sending)["delivery"] == "reply_started"
        await ended(agent_id)
    assert len(place.prompts) == (1 if stop else 2)


@pytest.mark.asyncio
async def test_start_stopped_before_anyone_takes_it_is_not_restarted(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.takes = False
    monkeypatch.setattr(runner_client, "TAKE_SECONDS", 0.3)
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        legacy = _Legacy()
        task = asyncio.create_task(_start(manager, caller, legacy))
        await until(agents_db.rows)
        (row,) = agents_db.rows()
        assert (await mcp_tools.kill(row["session_id"]))["status"] == "interrupted"
        with pytest.raises(ActionableError, match="中断された"):
            await task
    assert legacy.calls == 0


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
        legacy = _Legacy()
        agent_id = (await _start(manager, caller, legacy))["session_id"]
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
        await _start(manager, cwd, _Legacy())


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
        agent_id = (await _start(manager, caller, _Legacy(), f"{engine}:test/low"))["session_id"]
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
        agent_id = (await _start(manager, caller, _Legacy(), "agy:test/low"))["session_id"]
        assert (await mcp_tools.send_message(agent_id, "追加の本文"))["delivery"] == "queued"
        monkeypatch.setattr(runner.RunnerManager, "send_message", refuse)
        place.release.set()
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "依頼1件" in out, out
        assert "起動できない" in out and "追加の本文" in out, out
        assert ("送り直す" in out, "送り直さない" in out) == (resends, not resends), out


@pytest.mark.asyncio
async def test_send_asks_for_a_handoff_when_the_preferred_candidate_recovered(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.release.set()
    monkeypatch.setattr(runner.RunnerManager, "_preferred_candidate_recovered", AsyncMock(return_value=True))
    work = tmp_path / "work"
    work.mkdir()
    async with conversation(tmp_path, monkeypatch) as (manager, _backend):
        agent_id = (await _start(manager, work, _Legacy()))["session_id"]
        await ended(agent_id)
        assert (await mcp_tools.send_message(agent_id, "続けて"))["delivery"] == "reply_handoff_required"
        await ended(agent_id)
        monkeypatch.setattr(runner.RunnerManager, "_preferred_candidate_recovered", AsyncMock(return_value=False))
        work.rmdir()
        with pytest.raises(ActionableError) as refused:
            await mcp_tools.send_message(agent_id, "まだ続けて")
    assert refused.value.next_action is not None and "handoff_from" in refused.value.next_action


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
        agent_id = (await _start(manager, caller, _Legacy()))["session_id"]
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
        agent_id = (await _start(manager, caller, _Legacy()))["session_id"]
        for body in ("途中の追加", "次の追加"):
            await mcp_tools.send_message(agent_id, body)
        place.release.set()
        await ended(agent_id)
        with agents_db.connect() as connection:
            reports = agents_db.pending_reports(connection, [agent_id])
    messages = [json.loads(report["body"])["agent_message"] for report in reports]
    assert "待機中: a2-child" not in messages and "渡す間に終わった返答" in messages, messages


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
        agent_id = (await _start(manager, caller, _Legacy()))["session_id"]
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
        agent_id = (await _start(manager, caller, _Legacy()))["session_id"]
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
        agent_id = (await _start(manager, caller, _Legacy()))["session_id"]
        await ended(agent_id)
    async with conversation(tmp_path, monkeypatch, ANTHROPIC_API_KEY="dummy-value"):
        with pytest.raises(ActionableError):
            await mcp_tools.start(handoff_from=agent_id)
        await ended(agent_id)
        place.ensure()
        await until(lambda: len(place.prompts) == 2)
        await ended(agent_id)
    assert paid == [None]
