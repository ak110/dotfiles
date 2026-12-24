"""交代の途中も伝言を処置する主体を絶やさず、前任が処置しなかった伝言を後任が特定できる振る舞い。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物の操作で置き換える。
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from agent_toolkit._atk.loop import judgment, supervisor_handoff, supervisor_records, supervisor_wakes
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ids, _started
from agent_toolkit._atk.loop.supervisor_usage_wait_test import _waiting

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def _request_handoff(tmp_path: pathlib.Path, orchestrator: str, at: float = NOW) -> None:
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": orchestrator, "note": "引き継ぎ", "at": at}), encoding="utf-8"
    )


@pytest.mark.parametrize("held", [True, False])
def test_a_handoff_blocked_by_background_work_resumes_wakes(tmp_path: pathlib.Path, ops: FakeOps, held: bool) -> None:
    """求めた会話にバックグラウンドの処理が残ると区切りが来ず、交代も起こしも止まり続ける。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "running"
    if held:
        ops.held.add(orchestrator)
    _request_handoff(tmp_path, orchestrator, NOW + 10)
    ops.end("worker-a", status="failed")
    supervisor.step(NOW + supervisor_records.HANDOFF_STALL_SECONDS, "gen-1")
    assert not ops.sent, "求めた直後は、区切りを待って後任へ届ける"

    supervisor.step(NOW + 10 + supervisor_records.HANDOFF_STALL_SECONDS, "gen-1")
    if not held:
        assert not ops.sent, "モデルのturnが進む間は、区切りを待つ"
        return
    ((session, text),) = ops.sent
    assert session == orchestrator and _ids(text) == ["end-1"]
    assert "交代は未成立" in text and "バックグラウンドの処理" in text

    ops.held.clear()
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 40 + supervisor_records.HANDOFF_STALL_SECONDS, "gen-1")
    assert supervisor.state.generation == 2, "処理が終わった区切りで交代する"


def test_items_after_a_handoff_request_go_to_the_successor(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.state.pending.extend(
        [{"id": "msg-1", "note": "確認依頼", "queued_at": NOW}, {"id": "audit-1", "audit": "監査指摘", "queued_at": NOW}]
    )
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert [(session, _ids(text)) for session, text in ops.sent] == [(orchestrator, ["msg-1", "end-1", "audit-1"])]

    ops.status[orchestrator] = "running"
    _request_handoff(tmp_path, orchestrator)
    ops.end("worker-b")
    supervisor.step(NOW + sv.DELIVERY_DEADLINE_SECONDS + 100, "gen-1")
    assert len(ops.sent) == 1, "交代を求めた後は、turnの途中の前任へ届けない"

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + sv.DELIVERY_DEADLINE_SECONDS + 130, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor == orchestrator and supervisor.state.generation == 2 and not ops.stopped
    ops.status[successor] = "completed"
    supervisor.step(NOW + sv.DELIVERY_DEADLINE_SECONDS + 160, "gen-1")
    session, text = ops.sent[-1]
    assert session == successor and _ids(text) == ["end-2"], "求めた後に溜まった伝言は後任の最初の起こしに載る"


def test_a_failing_successor_launch_returns_delivery_to_the_requesting_predecessor(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    _request_handoff(tmp_path, orchestrator)
    ops.launch_results["orchestrator:1"] = "failed"
    supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.orchestrator == orchestrator and supervisor.state.pending_handoff is None
    assert supervisor.state.handoff_suspended is not None and not ops.stopped

    ops.end("worker-a")
    supervisor.step(NOW + 40, "gen-1")
    session, text = ops.sent[-1]
    assert session == orchestrator and "end-1" in _ids(text), "起動が成立しない間は前任が処置する"
    assert "交代の保留" in text

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 40 + supervisor_records.HANDOFF_RETRY_SECONDS, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor == orchestrator and supervisor.state.generation == 2 and not ops.stopped, "区切りで交代を試し直す"
    assert supervisor.state.handoff_suspended is None
    ops.end("worker-b")
    ops.status[successor] = "completed"
    supervisor.step(NOW + 100 + supervisor_records.HANDOFF_RETRY_SECONDS, "gen-1")
    assert ops.sent[-1][0] == successor and "end-2" in _ids(ops.sent[-1][1]), "後任の起動後は後任だけに届く"


@pytest.mark.parametrize("candidates", [[], ["codex:model/high"]])
def test_a_waiting_predecessor_is_replaced_only_when_another_candidate_can_start(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, candidates: list[str]
) -> None:
    """会話を替えると解除で再開する会話も失うため、使える候補がない間は前任の再開を待つ。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    monkeypatch.setattr(supervisor, "_stage_candidates", lambda _now: candidates)
    ops.quota[orchestrator] = _waiting(NOW + 3600)
    ops.end("worker-a")
    supervisor.step(NOW + 10, "gen-1")
    supervisor.step(NOW + 40, "gen-1")
    assert supervisor.state.generation == (2 if candidates else 1) and not ops.stopped
    if candidates:
        return
    del ops.quota[orchestrator]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 70, "gen-1")
    supervisor.step(NOW + 100, "gen-1")
    assert "end-1" in _ids(ops.sent[-1][1]) and ops.launches == ["orchestrator:0"]


def test_a_context_ceiling_handoff_does_not_return_to_the_predecessor(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.tokens[orchestrator] = 10**9
    ops.launch_results["orchestrator:1"] = "failed"
    supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.handoff_suspended is None and supervisor.state.pending_handoff is not None


def _successor_prompt(tmp_path: pathlib.Path, ops: FakeOps, text: str) -> tuple[sv.Supervisor, str]:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    note = tmp_path / "note.md"
    note.write_text(text, encoding="utf-8")
    judgment.update_lane_reason(tmp_path / "supervisor", orchestrator, "lane-01は統合しない")
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": orchestrator, "note": str(note)}), encoding="utf-8"
    )
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 40, "gen-1")
    assert supervisor.state.generation == 2
    return supervisor, ops.arguments[-1]["prompt"]


def test_a_long_handoff_keeps_the_ways_to_reach_ids_workers_and_lane_reason(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    sections = {"処理済みの伝言": "notice-80", "未回収の担当": "worker-b", "有効な指示": "公開しない"}
    text = "# 引き継ぎ\n\n" + "経過の説明。\n" * 3000 + "".join(f"\n## {name}\n\n{body}\n" for name, body in sections.items())
    _, prompt = _successor_prompt(tmp_path, ops, text)

    assert len(prompt.encode()) < supervisor_handoff.HANDOFF_EXCERPT_BYTES + 2000
    assert str(tmp_path / "note.md") in prompt and "開き直さない" not in prompt
    lines = text.splitlines()
    for name in sections:
        found = re.search(rf"^- (\d+)行目: ## {name}$", prompt, re.MULTILINE)
        assert found is not None and lines[int(found[1]) - 1] == f"## {name}"
    assert "lane-01は統合しない" in (tmp_path / "supervisor" / "contract.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("size", [supervisor_handoff.HANDOFF_EXCERPT_BYTES + 1, supervisor_handoff.HANDOFF_FULL_BYTES])
def test_an_ordinary_handoff_is_delivered_in_full(tmp_path: pathlib.Path, ops: FakeOps, size: int) -> None:
    text = "a" * size
    _, prompt = _successor_prompt(tmp_path, ops, text)
    assert text in prompt and "開き直さない" in prompt


def test_a_long_handoff_without_headings_points_to_the_rest(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    _, prompt = _successor_prompt(tmp_path, ops, "a" * (supervisor_handoff.HANDOFF_FULL_BYTES + 1))
    assert "見出しはない。1行目から読む" in prompt and "a" * 100 not in prompt


@pytest.mark.parametrize("failed_launch", [False, True])
def test_a_written_handoff_reaches_the_successor_of_a_failed_predecessor(
    tmp_path: pathlib.Path, ops: FakeOps, failed_launch: bool
) -> None:
    """後任の起動が1回失敗して前任へ戻った後に、前任が失敗で終わる場合を含む。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    note = tmp_path / "note.md"
    note.write_text("lane-02の判断は保留", encoding="utf-8")
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": orchestrator, "note": str(note)}), encoding="utf-8"
    )
    if failed_launch:
        ops.launch_results["orchestrator:1"] = "failed"
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 10, "gen-1")
        assert supervisor.state.handoff_suspended is not None and supervisor.state.orchestrator == orchestrator
    ops.status[orchestrator] = "failed"
    supervisor.step(NOW + 40, "gen-1")
    assert supervisor.state.generation == 2
    assert "lane-02の判断は保留" in ops.arguments[-1]["prompt"]


def test_a_handoff_survives_the_pause_after_repeated_failures(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    note = tmp_path / "note.md"
    note.write_text("lane-02の判断は保留", encoding="utf-8")
    supervisor.state.handoff_suspended = {"reason": "オーケストレーターの求め", "note": str(note)}
    supervisor.state.failures = [NOW] * (supervisor_handoff.FAILURE_LIMIT - 1)
    ops.status[orchestrator] = "failed"
    supervisor.step(NOW + 10, "gen-1")
    paused = supervisor.state.failure_pause_until
    assert paused is not None
    ops.status[orchestrator] = "failed"
    supervisor.step(paused + 1, "gen-1")
    assert supervisor.state.generation == 2
    assert "lane-02の判断は保留" in ops.arguments[-1]["prompt"]


def test_a_request_of_an_earlier_version_does_not_replace_the_successor(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """会話を書かない求めは担当のIDだけで照らすため、別の理由の交代で替わった後任の求めに見える。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    _request_handoff(tmp_path, orchestrator)
    ops.status[orchestrator] = "failed"
    supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.generation == 2 and supervisor.state.orchestrator == orchestrator
    assert not (tmp_path / "supervisor" / "handoff.json").exists()
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 40, "gen-1")
    assert supervisor.state.generation == 2


def test_policies_are_told_again_after_the_conversation_changes(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """後任の依頼に載った一覧が、前任へ伝えた一覧へ戻っても伝える。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.box = tmp_path
    monkeypatch.setattr(supervisor_wakes.provisional, "orchestrator_notice", lambda *_args: "一覧1")
    attempt: supervisor_records.WakeAttempt = {
        "session": orchestrator,
        "text": None,
        "items": [],
        "at": NOW,
        "periodic": {},
        "cutoff": None,
        "token_notice": False,
        "idle_since": None,
    }
    assert "一覧1" in supervisor._with_policies("伝言", attempt)
    supervisor._accept_wake(attempt)
    assert supervisor._with_policies("伝言", attempt) == "伝言"
    ops.status[orchestrator] = "failed"
    supervisor.box = None
    supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.generation == 2 and supervisor.state.orchestrator == orchestrator
    supervisor.box = tmp_path
    assert "一覧1" in supervisor._with_policies("伝言", attempt)


def test_the_note_of_an_unfinished_predecessor_is_shown_to_the_next_successor(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    _request_handoff(tmp_path, orchestrator)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    for offset, generation in ((40, 3), (70, 4)):
        ops.status[orchestrator] = "failed"
        supervisor.step(NOW + offset, "gen-1")
        assert supervisor.state.generation == generation
        assert "前任が始める時に受け取った引き継ぎは`引き継ぎ`にある" in ops.arguments[-1]["prompt"]
