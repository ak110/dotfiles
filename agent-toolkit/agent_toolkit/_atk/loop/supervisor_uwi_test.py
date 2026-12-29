from __future__ import annotations

import datetime
import pathlib

import pytest

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._atk.wi import frontmatter, lease_owner, uwi_answers, uwi_thread
from agent_toolkit._common import session_state, uwi_watch
from agent_toolkit._testing.wi_bodies import question_json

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
    assert not ops.sent, "追送の期限前はターンの区切りを待つ"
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
    ops = FakeOps(tmp_path)
    supervisor, orchestrator, notes = _boxed(tmp_path, ops)
    sid = supervisor.supervisor_id
    answered = _put(notes, 1, sid, answer="承認する\n")
    assert uwi_watch.add(sid, [answered])
    supervisor.step(NOW + 5, "gen-1")

    ops.status[orchestrator] = "failed"
    supervisor.step(NOW + 10, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor == orchestrator and supervisor.state.generation == 2
    ops.status[successor] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert [target for target, text in ops.sent if f"UWI {answered}" in text] == [successor]


@pytest.mark.parametrize(
    ("answer", "holder", "launches"),
    [("A", None, 0), ("なぜその2つなのか", None, 1), ("これも見て", "delegate", 0), ("これも見て", "process_loop", 1)],
)
def test_only_a_written_answer_nobody_is_replying_to_asks_for_a_reply_delegate(
    tmp_path: pathlib.Path, answer: str, holder: str | None, launches: int
) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator, notes = _boxed(tmp_path, ops)
    name = _put(notes, 1, supervisor.supervisor_id)
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
    thread = uwi_thread.new_question_thread(question)
    data: dict[str, object] = {"state": "inbox", "target_repo": _REPO, "type": "uwi", "question_type": "choice"}
    if holder is not None:
        kind = lease_owner.Kind(holder)
        owner = lease_owner.Owner("a" * 32, place.current().host, kind, "s", None, datetime.datetime.now(datetime.UTC))
        data |= {"state": "processing", "owner": owner.to_frontmatter()}
    body = thread.with_posts([*thread.posts, uwi_thread.user_post(answer)]).render()
    (notes / "2026" / "12" / name).write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
    assert uwi_watch.add(supervisor.supervisor_id, [name])
    supervisor.step(NOW + 5, "gen-1")
    ops.status[orchestrator] = "completed"
    ops.end(orchestrator)
    supervisor.step(NOW + 10, "gen-1")
    assert f"UWI {name}（{_REPO}）に回答した" in ops.sent[-1][1]
    assert ops.sent[-1][1].count("--role user-reply") == launches
