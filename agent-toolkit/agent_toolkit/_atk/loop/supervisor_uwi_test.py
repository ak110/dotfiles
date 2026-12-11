"""オーケストレーターが投入したUWIへの回答を、スーパーバイザーが定期のキューの再判定を待たずに届けること。

オーケストレーターが投入したUWIの投入元はスーパーバイザーの会話IDになり、その会話ではPostToolUseのhookが働かない。
2026-12-11、回答から反映まで定期の`queue`（30分ごと）を待った。
pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk.loop import periodic, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._atk.wi import uwi_answers
from agent_toolkit._common import session_state, uwi_watch

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_REPO = "github.com/ak110/dotfiles"


def _put(notes: pathlib.Path, index: int, submitter: str, *, answer: str = "", state: str = "inbox") -> str:
    name = f"20261211-000000-{index:03d}.md"
    path = notes / "2026" / "12" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nstate: {state}\ntarget_repo: {_REPO}\ntype: uwi\nsubmitter_session: {submitter}\n---\n\n"
        "## 質問\n\n承認するか\n\n## 回答\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n"
        f"{answer}",
        encoding="utf-8",
    )
    return name


def _boxed(tmp_path: pathlib.Path, ops: FakeOps) -> tuple[sv.Supervisor, str, pathlib.Path]:
    notes = tmp_path / "private-notes"
    notes.mkdir()
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops, box=notes)
    supervisor.step(NOW, "gen-1")
    assert supervisor.state.orchestrator is not None
    return supervisor, supervisor.state.orchestrator, notes


def test_an_answer_reaches_the_orchestrator_once_at_its_next_turn_boundary(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator, notes = _boxed(tmp_path, ops)
    sid = supervisor.supervisor_id
    answered = _put(notes, 1, sid, answer="承認する\n")
    unanswered = _put(notes, 2, sid)
    closed = _put(notes, 3, sid, state="adopted")
    assert uwi_watch.add(sid, [answered, unanswered, closed])

    supervisor.step(NOW + 5, "gen-1")
    assert not ops.sent, "オーケストレーターのturnの実行中は送らない"
    assert [item["id"] for item in supervisor.state.pending] == [f"uwi-{answered}"]
    state = session_state.read_state(sid)
    assert uwi_watch.awaiting(state) == [unanswered], "届ける項目と終了したUWIを記録から外す"
    assert uwi_answers.delivered(state, answered) and not uwi_answers.delivered(state, closed)

    ops.status[orchestrator] = "completed"
    ops.end(orchestrator)
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1
    assert f"UWI {answered}（{_REPO}）に回答した" in ops.sent[0][1]
    assert unanswered not in ops.sent[0][1] and closed not in ops.sent[0][1]

    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1, "同じ回答を二度届けない"


def test_an_answer_waiting_for_delivery_reaches_the_successor(tmp_path: pathlib.Path) -> None:
    """届ける前にオーケストレーターが交代しても、項目はスーパーバイザーに残り後任へ届く。  pyfltr: allow-comment"""
    ops = FakeOps(tmp_path)
    supervisor, orchestrator, notes = _boxed(tmp_path, ops)
    sid = supervisor.supervisor_id
    answered = _put(notes, 1, sid, answer="承認する\n")
    assert uwi_watch.add(sid, [answered])
    supervisor.step(NOW + 5, "gen-1")

    ops.status[orchestrator] = "failed"
    supervisor.step(NOW + 10, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator)
    ops.status[successor] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert [target for target, text in ops.sent if f"UWI {answered}" in text] == [successor]


def test_a_failed_record_update_does_not_queue_the_same_answer_twice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """記録を外す保存に失敗しても、待っている項目と同じUWIは重ねず、次の点検で外し直す。  pyfltr: allow-comment"""
    ops = FakeOps(tmp_path)
    supervisor, _orchestrator, notes = _boxed(tmp_path, ops)
    sid = supervisor.supervisor_id
    answered = _put(notes, 1, sid, answer="承認する\n")
    assert uwi_watch.add(sid, [answered])
    monkeypatch.setattr(uwi_answers, "forget", lambda *_args: False)
    supervisor.step(NOW + 5, "gen-1")
    supervisor.step(NOW + 6, "gen-1")
    assert [item["id"] for item in supervisor.state.pending] == [f"uwi-{answered}"]
    assert uwi_watch.awaiting(session_state.read_state(sid)) == [answered]

    monkeypatch.undo()
    supervisor.step(NOW + 7, "gen-1")
    assert [item["id"] for item in supervisor.state.pending] == [f"uwi-{answered}"]
    assert uwi_watch.awaiting(session_state.read_state(sid)) == []


def test_a_record_update_failing_past_the_delivery_and_a_restart_still_delivers_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """記録を外す保存が配送の受理とスーパーバイザーの再起動をまたいで失敗し続けても、同じ回答は1回だけ届く。

    2026-12-11の実行レビューで、配送の受理で項目が消えた後、記録に残ったUWIを項目にし直して2回届けた。
    回復した後は記録から外れ、項目にした記録も刈られる。  pyfltr: allow-comment
    """
    ops = FakeOps(tmp_path)
    supervisor, orchestrator, notes = _boxed(tmp_path, ops)
    sid = supervisor.supervisor_id
    answered = _put(notes, 1, sid, answer="承認する\n")
    assert uwi_watch.add(sid, [answered])
    monkeypatch.setattr(uwi_answers, "forget", lambda *_args: False)
    supervisor.step(NOW + 5, "gen-1")
    ops.status[orchestrator] = "completed"
    ops.end(orchestrator)
    supervisor.step(NOW + 10, "gen-1")
    assert len([text for _target, text in ops.sent if f"UWI {answered}" in text]) == 1
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20, "gen-1")

    restarted = sv.Supervisor(tmp_path / "supervisor", ops, box=notes)
    ops.status[orchestrator] = "completed"
    ops.end(orchestrator)
    restarted.step(NOW + 30, "gen-1")
    ops.status[orchestrator] = "completed"
    restarted.step(NOW + 40, "gen-1")
    assert len([text for _target, text in ops.sent if f"UWI {answered}" in text]) == 1, "同じ回答を二度届けない"
    assert uwi_watch.awaiting(session_state.read_state(sid)) == [answered]

    monkeypatch.undo()
    restarted.step(NOW + 50, "gen-1")
    restarted.step(NOW + 60, "gen-1")
    assert uwi_watch.awaiting(session_state.read_state(sid)) == []
    assert restarted.state.uwi_answers_queued == []
    assert len([text for _target, text in ops.sent if f"UWI {answered}" in text]) == 1


@pytest.mark.parametrize("trigger", ["held", "overdue", "periodic"])
def test_an_answer_rides_only_the_turn_boundary_and_a_lost_steer_reply_does_not_repeat_it(
    tmp_path: pathlib.Path, trigger: str
) -> None:
    """実行中のturnへの追送（結果の保留中、最古の項目の期限超過、単独で起こす定期仕事の期日）にUWIの回答を載せない。

    追送の応答を失うと項目を残して送り直すため、載せると同じ回答が次のturnの区切りでもう一度届く。
    回答は他の項目の追送に同居せず、次のturnの区切りで1回だけ届く。  pyfltr: allow-comment
    """
    ops = FakeOps(tmp_path)
    supervisor, orchestrator, notes = _boxed(tmp_path, ops)
    sid = supervisor.supervisor_id
    answered = _put(notes, 1, sid, answer="承認する\n")
    marker = f"UWI {answered}"
    if trigger == "held":
        ops.end("worker-a")
        ops.held.add(orchestrator)
        steer_at = NOW + 10
    elif trigger == "overdue":
        ops.end("worker-a")
        supervisor.step(NOW + 10, "gen-1")
        assert not ops.sent
        steer_at = NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS
    else:
        steer_at = NOW + periodic.JOBS[0].interval
    assert uwi_watch.add(sid, [answered])
    original_send = ops.send

    def delivered_but_reply_lost(session_id: str, text: str) -> str | None:
        original_send(session_id, text)
        return None

    ops.send = delivered_but_reply_lost  # type: ignore[method-assign]
    supervisor.step(steer_at, "gen-1")
    assert len(ops.sent) == 1, "他の契機の追送は送る"
    assert marker not in ops.sent[0][1], "UWIの回答は追送に同居しない"
    assert f"uwi-{answered}" in [item["id"] for item in supervisor.state.pending]

    ops.send = original_send  # type: ignore[method-assign]
    ops.held.discard(orchestrator)
    ops.status[orchestrator] = "completed"
    ops.end(orchestrator)
    supervisor.step(steer_at + 5, "gen-1")
    ops.status[orchestrator] = "completed"
    supervisor.step(steer_at + 10, "gen-1")
    assert [target for target, body in ops.sent if marker in body] == [orchestrator], "回答の受理は1回だけ"


def test_an_overdue_answer_alone_does_not_steer_an_end_before_its_own_deadline(tmp_path: pathlib.Path) -> None:
    """追送に載せないUWIの回答は、追送の期限判定にも数えない。

    古い回答だけが期限を超えても、期限前の担当の終了を実行中のturnへ追送しない。
    その終了は自身の期限を超えた時に追送し、回答は次のturnの区切りで1回だけ届く。  pyfltr: allow-comment
    """
    ops = FakeOps(tmp_path)
    supervisor, orchestrator, notes = _boxed(tmp_path, ops)
    sid = supervisor.supervisor_id
    answered = _put(notes, 1, sid, answer="承認する\n")
    assert uwi_watch.add(sid, [answered])
    supervisor.step(NOW + 5, "gen-1")
    assert not ops.sent and f"uwi-{answered}" in [item["id"] for item in supervisor.state.pending]

    late = NOW + 5 + supervisor_records.DELIVERY_DEADLINE_SECONDS
    assert not supervisor._due_jobs(late) and not ops.held
    ops.end("worker-a")
    supervisor.step(late, "gen-1")
    assert not ops.sent, "期限を超えたのが追送に載せない回答だけなら、実行中のturnへ送らない"

    ops.replies.append("steered")
    supervisor.step(late + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1] and f"UWI {answered}" not in ops.sent[0][1]

    ops.status[orchestrator] = "completed"
    ops.end(orchestrator)
    supervisor.step(late + supervisor_records.DELIVERY_DEADLINE_SECONDS + 5, "gen-1")
    assert [target for target, body in ops.sent if f"UWI {answered}" in body] == [orchestrator]
