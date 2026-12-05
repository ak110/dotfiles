"""レーンの操作の実行器が、未配送を成功にせず、実物と照合して再実行で同じ結果へ収束することを確かめる。  pyfltr: allow-comment

外部CLI（`atk agents`・`atk wi`・`atk lane`）は子プロセスの代わりに応答を返す偽物へ差し替え、
Gitの照合は実際のリポジトリで行う。再起動の試験は実際の記録（`events.jsonl`）と`runner`の実行の経路を通す。
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import typing

import pytest

from agent_toolkit._atk.loop import children, lanes, observe, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store

NOW = 1_800_000_000.0
HEAD = "a" * 40
T: dict[str, typing.Any] = {"lane_id": "lane-01", "lane_uid": "lane-01-u", "generation": 0}
PERMIT = m.Order(delivery_id="lane-01-u-g0-order", verb="統合許可", text="許可", approved_head=HEAD)


def lane(**fields: typing.Any) -> m.Lane:
    values: dict[str, typing.Any] = {
        "lane_id": "lane-01",
        "uid": "lane-01-u",
        "repo": "r",
        "wis": ("w.md",),
        "phase": m.LanePhase.INTEGRATING,
        "phase_since": NOW,
        "created_at": NOW,
        "session_id": "s-1",
        "approved_head": HEAD,
        "order": PERMIT,
    }
    return m.Lane(**{**values, **fields})


def state(item: m.Lane, **fields: typing.Any) -> m.LoopState:
    return m.LoopState(scheduler_id="x", lanes={item.lane_id: item}, **fields)


class Crash(BaseException):
    """操作の途中でスケジューラーかagents_serverが落ちたことを表す。  pyfltr: allow-comment"""


class Agents:
    """agents_serverの代わり。配送IDを受理の前に予約し、受理で確定する（送信先の契約）。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.marks: dict[str, str] = {}
        self.accepted: list[str] = []
        self.status: str | None = "running"
        self.kill_code = 0
        self.calls: list[list[str]] = []
        self.crash: str | None = None

    def __call__(self, args: typing.Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        args = list(args)
        self.calls.append(args)
        if args[:2] == ["agents", "send-message"]:
            return self._send(json.loads(args[3])["delivery_id"])
        if args[:2] == ["agents", "kill"]:
            if self.kill_code == 0:
                self.status = "interrupted"
            return subprocess.CompletedProcess(args, self.kill_code, "", "kill failed" if self.kill_code else "")
        if args[:2] == ["agents", "show"]:
            if self.status is None:
                return subprocess.CompletedProcess(args, 1, "", f"unknown session: {args[2]}")
            return self._ok({"status": self.status})
        return self._ok({})

    def _send(self, delivery_id: str) -> subprocess.CompletedProcess[str]:
        known = self.marks.get(delivery_id)
        if known is not None:
            return self._ok({"delivery": "reply_duplicate" if known == "accepted" else "reply_ambiguous"})
        self.marks[delivery_id] = "reserved"
        self.accepted.append(delivery_id)
        if self.crash == "受理と確定の間":
            raise Crash
        self.marks[delivery_id] = "accepted"
        if self.crash == "受理の後・スケジューラーの記録前":
            raise Crash
        return self._ok({"delivery": "reply_started"})

    @staticmethod
    def _ok(payload: dict[str, typing.Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, json.dumps(payload), "")


@pytest.fixture(name="agents")
def _agents(monkeypatch: pytest.MonkeyPatch) -> Agents:
    fake = Agents()
    monkeypatch.setattr(children, "atk", fake)
    monkeypatch.setattr(lanes, "_STOP_CONFIRM_SECONDS", 0.0)
    return fake


def send() -> m.SendToLane:
    return m.SendToLane(order=PERMIT, **T)


def _listing(worker: dict[str, str] | None) -> typing.Callable[..., subprocess.CompletedProcess[str]]:
    """`atk agents list`の代わり。実物と同じく、エージェント向けを求めた時だけJSONを返す。  pyfltr: allow-comment"""

    def fake(args: typing.Sequence[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        args = list(args)
        if args[:2] == ["agents", "list"]:
            if worker is None:
                return subprocess.CompletedProcess(args, 4, "", "agents_serverのルートsession対応を確認できません。")
            if not kwargs.get("machine_output"):
                return subprocess.CompletedProcess(args, 0, f"x\n└─ {worker['session_id']} {worker['label']}\n", "")
            return subprocess.CompletedProcess(args, 0, json.dumps({"sessions": [worker]}), "")
        if args[:2] == ["agents", "start"]:
            return subprocess.CompletedProcess(args, 0, json.dumps({"session_id": "s-new"}), "")
        return subprocess.CompletedProcess(args, 0, "{}", "")

    return fake


@pytest.mark.parametrize(
    ("worker", "expected"),
    [
        ({"session_id": "s-2", "label": "lane-01-exec", "cwd": "/wt", "status": "running"}, "s-2"),
        (None, "s-new"),
    ],
)
def test_start_adopts_the_worker_started_before_the_crash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, worker: dict[str, str] | None, expected: str
) -> None:
    """起動の後に落ちた再実行は起動済みの担当を使い、rootがまだ無ければ新しく起動する。  pyfltr: allow-comment"""
    monkeypatch.setattr(children, "atk", _listing(worker))
    monkeypatch.setattr(children, "ensure_service", lambda _session: None)
    monkeypatch.setattr(lanes, "lane_directory", lambda _lane_id: tmp_path)
    monkeypatch.setattr(lanes, "_fresh", lambda _lane: {})
    resources = m.LaneResources(record_path=str(tmp_path / "r.json"), repo_path="/repo", worktree="/wt", branch="b")
    item = lane(phase=m.LanePhase.LAUNCHING, session_id=None, order=None, resources=resources)
    assert lanes.execute(m.StartWorker(**T), state(item)) == ("ok", expected)


@pytest.mark.parametrize(
    ("code", "payload", "outcome"),
    [
        (0, {"delivery": "reply_failed"}, "failed"),
        (0, {"delivery": "reply_handoff_required"}, "gone"),
        (0, {"delivery": "reply_ambiguous"}, "unconfirmed"),
        (1, {}, "gone"),
    ],
    ids=["未配送", "続行できない担当", "結果不明", "消えた担当"],
)
def test_send_outcome_follows_the_delivery(monkeypatch, code: int, payload: dict, outcome: str) -> None:
    stderr = "unknown session: s-1" if code else ""
    monkeypatch.setattr(
        children, "atk", lambda args, **_k: subprocess.CompletedProcess(args, code, json.dumps(payload), stderr)
    )
    assert lanes.execute(send(), state(lane()))[0] == outcome


def test_permit_carries_the_delivery_id_and_the_approved_head(agents: Agents) -> None:
    outcome, detail = lanes.execute(send(), state(lane()))
    assert outcome == "ok" and "reply_started" in detail
    arguments = json.loads(agents.calls[-1][3])
    assert arguments["delivery_id"] == PERMIT.delivery_id and HEAD in arguments["supplement"]
    assert lanes.execute(send(), state(lane()))[0] == "ok"
    assert agents.accepted == [PERMIT.delivery_id]


def test_op_of_another_lane_or_generation_is_not_executed(agents: Agents) -> None:
    assert lanes.execute(send(), state(lane(uid="lane-01-new")))[0] == "failed"
    assert lanes.execute(send(), state(lane(generation=1)))[0] == "failed"
    assert agents.calls == []


def test_stop_succeeds_only_after_the_worker_has_ended(agents: Agents) -> None:
    stop = m.StopWorker(**T)
    agents.kill_code = 1
    outcome, detail = lanes.execute(stop, state(lane()))
    assert outcome == "failed" and "止まっていない" in detail
    agents.status = None
    assert lanes.execute(stop, state(lane()))[0] == "ok"
    agents.kill_code, agents.status = 0, "running"
    assert lanes.execute(stop, state(lane())) == ("ok", "担当の終了を確かめた（interrupted）")


def _queue(*rows: tuple[str, str], problems: tuple[str, ...] = ()) -> m.QueueSnapshot:
    return m.QueueSnapshot(
        rows=tuple(
            m.QueueRow(
                file=name,
                repo="r",
                type="AWI",
                state=value,
                ready=False,
                priority="normal",
                summary=name,
                owner="x" if value == "processing" else None,
            )
            for name, value in rows
        ),
        problems=problems,
    )


class Queue:
    """WIキューの代わり。`return-to-inbox`は指定したWIを戻し、1件でも処理中でなければ全体を拒否する。  pyfltr: allow-comment"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: dict[str, str], problems: tuple[str, ...] = ()) -> None:
        self.rows = rows
        self.problems = problems
        self.returned: list[list[str]] = []
        monkeypatch.setattr(observe, "read_queue", lambda: _queue(*self.rows.items(), problems=self.problems))
        monkeypatch.setattr(children, "atk", self)

    def __call__(self, args: typing.Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        names = list(args[2:])
        self.returned.append(names)
        if any(self.rows.get(name) != "processing" for name in names):
            return subprocess.CompletedProcess(list(args), 2, "", "processingに存在しない")
        self.rows.update(dict.fromkeys(names, "inbox"))
        return subprocess.CompletedProcess(list(args), 0, "", "")


def _closing(*wis: str) -> m.LoopState:
    return state(lane(phase=m.LanePhase.CLOSING, closing="returned", wis=wis))


def test_returning_wis_returns_only_those_still_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """再レビュー#3: 一部が既に受付にあっても、残りのWIだけを返して成功する。  pyfltr: allow-comment"""
    queue = Queue(monkeypatch, {"a.md": "inbox", "b.md": "processing"})
    finish = m.FinishLane(outcome="returned", **T)
    assert lanes.execute(finish, _closing("a.md", "b.md"))[0] == "ok"
    assert queue.returned == [["b.md"]] and queue.rows == {"a.md": "inbox", "b.md": "inbox"}
    assert lanes.execute(finish, _closing("a.md", "b.md"))[0] == "ok"
    assert queue.returned == [["b.md"]]


@pytest.mark.parametrize(
    ("rows", "problems"),
    [({"w.md": "inbox"}, ("private-notesを解決できない",)), ({"other.md": "inbox"}, ())],
    ids=["キューを読めない", "対象がキューに無い"],
)
def test_returning_wis_fails_when_the_queue_cannot_confirm(monkeypatch, rows: dict, problems: tuple) -> None:
    Queue(monkeypatch, {} if problems else rows, problems)
    assert lanes.execute(m.FinishLane(outcome="returned", **T), _closing("w.md"))[0] == "failed"


def _git(cwd: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_adopted_lane_is_finished_only_when_path_registration_and_branch_are_gone(
    tmp_path: pathlib.Path, agents: Agents
) -> None:
    """再レビュー#5: 登録とbranchが消えても、実ディレクトリが残る間は回収済みにしない。  pyfltr: allow-comment"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "init")
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "lane-b", str(worktree))
    resources = m.LaneResources(
        record_path=str(tmp_path / "gone.json"), repo_path=str(repo), worktree=str(worktree), branch="lane-b"
    )
    closing = state(lane(phase=m.LanePhase.CLOSING, closing="adopted", resources=resources))
    finish = m.FinishLane(outcome="adopted", **T)
    outcome, detail = lanes.execute(finish, closing)
    assert outcome == "failed" and "Gitのworktree登録" in detail and "branch" in detail
    _git(repo, "worktree", "remove", str(worktree))
    _git(repo, "branch", "-D", "lane-b")
    worktree.mkdir()
    outcome, detail = lanes.execute(finish, closing)
    assert outcome == "failed" and "実ディレクトリ" in detail and "Gitのworktree登録" not in detail
    worktree.rmdir()
    assert lanes.execute(finish, closing) == ("ok", "作業ツリーの実パス・Git登録・branchの消失を確かめた")
    assert not [call for call in agents.calls if call[:2] == ["lane", "delete"]]


def _runner(directory: pathlib.Path, before: m.LoopState) -> runner._Runner:  # pylint: disable=protected-access
    (directory / "base.json").write_text(json.dumps({"state": before.model_dump(mode="json"), "keys": {}}), encoding="utf-8")
    return runner._Runner(directory, selection=False)  # pylint: disable=protected-access


@pytest.mark.parametrize(
    ("stop_at", "delivered"),
    [("止まらない", True), ("受理の後・スケジューラーの記録前", True), ("受理と確定の間", False)],
)
def test_permit_is_accepted_once_wherever_the_scheduler_or_the_server_stopped(
    tmp_path: pathlib.Path, agents: Agents, stop_at: str, delivered: bool
) -> None:
    first = _runner(tmp_path, state(lane()))
    agents.crash = None if stop_at == "止まらない" else stop_at
    if agents.crash:
        with pytest.raises(Crash):
            first._execute()  # pylint: disable=protected-access
        agents.crash = None
    restarted = runner._Runner(tmp_path, selection=False)  # pylint: disable=protected-access
    restarted._reconcile()  # pylint: disable=protected-access
    restarted._execute()  # pylint: disable=protected-access
    restarted._execute()  # pylint: disable=protected-access
    assert agents.accepted == [PERMIT.delivery_id]
    order = loop_store.Store(tmp_path).state.lanes["lane-01"].order
    assert order is not None
    # 受理と確定の間で落ちた配送は結果不明として保留し、再送しない（相の期限でエスカレーションする）。  # pyfltr: allow-comment
    assert (order.delivered_to, order.unconfirmed_to) == (("s-1", None) if delivered else (None, "s-1"))
