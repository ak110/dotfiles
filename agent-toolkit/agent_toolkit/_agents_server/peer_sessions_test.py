from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import agent_operations, peer_sessions, service_state
from agent_toolkit._atk.loop import lane_review_rounds
from agent_toolkit._common import agents_db, state_paths
from agent_toolkit._testing import runner_review_support
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import Place, conversation, ended, start_explore
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_PREFERENCE = {"preferred": {"engine": "claude", "model": "haiku", "effort": "low"}, "reason": "preferred"}


def _row(agent_id: str) -> Any:
    with agents_db.connect() as connection:
        return agents_db.agent(connection, agent_id)


def _save(agent_id: str, resume: Any) -> None:
    with agents_db.connect() as connection:
        connection.execute("UPDATE agents SET resume=? WHERE id=?", (json.dumps(resume), agent_id))


def _break(agent_id: str) -> None:
    saved = json.loads(_row(agent_id)["resume"])
    saved["fields"]["directory"] = saved["fields"].pop("cwd")
    _save(agent_id, saved)


@pytest.mark.asyncio
@pytest.mark.cpu_limit(2.0, reason="担当2件の起動と追送を実際の担当の処理で通し、ほかの担当の行の読み取りまで確かめる。")
@pytest.mark.parametrize("broken", ["peer", "target"])
async def test_send_depends_only_on_the_targets_saved_state(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: str,
) -> None:
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        target = (await start_explore(asker, caller))["session_id"]
        await ended(target)
        peer = (await start_explore(asker, caller))["session_id"]
        await ended(peer)
        resume = peer_sessions.decode_resume(_row(target))
        assert resume is not None
        # ほかの担当の応答を調べてから続ける場合を作る。 pyfltr: allow-comment(判断の理由)
        resume = dataclasses.replace(resume, launch_preference=_PREFERENCE, explicit_role_model=False)
        _save(target, service_state._StateCodec().encode(resume))
        _break(peer if broken == "peer" else target)
        with caplog.at_level(logging.WARNING):
            if broken == "peer":
                reply = await agent_operations.send_message(target, "続きの指示")
                assert (reply["delivery"], reply["session_id"]) == ("reply_started", target)
                await ended(target)
                assert "続きの指示" in place.prompts[-1] and len(place.prompts) == 3
                assert [found.session_id for found in peer_sessions.of_agents("root-session")] == [target]
                assert set(peer_sessions.launch_records()) == {resume.session_id}
            else:
                with pytest.raises(ValueError) as failure:
                    await agent_operations.send_message(target, "続きの指示")
                assert "resumeに必要な項目がない: cwd。このバージョンにない項目: directory" in str(failure.value)
                assert str(caller) not in str(failure.value)
    unread = {record.getMessage() for record in caplog.records if "resume_unreadable" in record.getMessage()}
    assert unread == {
        f"resume_unreadable agent={peer if broken == 'peer' else target} "
        "error=ValueError: 保存したresumeに必要な項目がない: cwd。このバージョンにない項目: directory"
    }


def test_only_non_default_fields_are_saved() -> None:
    codec = service_state._StateCodec()
    resume = peer_sessions.SessionResumeState("conversation", "/work", None, None, "claude", started_at=None)
    saved: Any = codec.encode(resume)
    assert set(saved["fields"]) == {"session_id", "cwd", "model", "effort", "engine", "started_at", "updated_at"}
    assert codec.decode(saved) == resume
    changed = dataclasses.replace(resume, claude_blocks={"接続": {"until": 1.0}})
    assert codec.decode(codec.encode(changed)) == changed


def test_lane_reviews_follow_replaced_workers_and_legacy_launchers() -> None:
    codec = service_state._StateCodec()
    row = {"status": "completed", "turn_seq": 1}
    worker = peer_sessions.SessionResumeState(
        "first",
        "/work",
        None,
        None,
        "claude",
        task_role="exec.subagent.md",
        prompt="開始\n入力:\nレーン識別子: lane-a\n## 手順・参照資料\n例\n入力:\nレーン識別子: lane-b",
    )
    with agents_db.connect() as connection:

        def save(resume: peer_sessions.SessionResumeState, launcher: str) -> str:
            return agents_db.adopt(
                connection,
                resume.session_id,
                caller={},
                resume=codec.encode(resume),
                row=row,
                owner_root="root",
                owner_writer="writer",
                launcher=launcher,
                cwd="/work",
                plugin_root="",
            )

        agent = save(worker, "root")
        agents_db.insert_message(connection, agent, "replace", {"previous": {"resume": codec.encode(worker), "row": row}})
        successor = dataclasses.replace(worker, session_id="next", prompt="引き継ぎ")
        agents_db.update(connection, agent, conv_id="next", resume=codec.encode(successor))
        save(dataclasses.replace(worker, session_id="other", prompt="開始\n入力:\nレーン識別子: lane-b"), "root")
        for parent in ("first", "legacy", "other"):
            save(
                dataclasses.replace(worker, session_id=f"review-{parent}", task_role="exec-review.subagent.md", prompt="確認"),
                parent,
            )
    records = peer_sessions.launch_records(lanes={"lane-a"}, legacy={"legacy"})
    assert set(records) == {"first", "next", "review-first", "review-legacy"}
    assert records["first"]["handoff_successor"] == "next"
    sessions = lane_review_rounds.collect_sessions(state_paths.state_dir(), {"lane-a"}, "root")
    assert sessions.supervisor_lanes == {"lane-a"}
    assert [name for name, _ in sessions.reviews["lane-a"]] == ["review-first"]


@pytest.mark.parametrize("saved_by", ["previous", "current"])
def test_the_ended_turn_is_read_only_from_the_row(saved_by: str) -> None:
    codec = service_state._StateCodec()
    agent_id = runner_review_support.record_review("/work", "前の結果", "後の結果")
    saved = json.loads(_row(agent_id)["resume"])
    assert set(saved["fields"]).isdisjoint({"status", "turn_seq", "finalized_at", "result_delivered"})
    if saved_by == "previous":
        old = {"status": "running", "turn_seq": 1, "finalized_at": "2000-01-01", "retention_deadline": 1.0}
        saved["fields"].update({name: codec.encode(value) for name, value in old.items()})
        _save(agent_id, saved)
    resume = peer_sessions.agent_resume(agent_id)
    assert resume is not None
    assert (resume.status, resume.turn_seq, resume.finalized_at) == ("completed", 2, "2099-01-01T00:00:00+00:00")
    assert resume.result_delivered
