"""レーンの作用の実行器が、外部CLIの非0と未配送を成功にせず、再実行で同じ結果へ収束することを確かめる。  pyfltr: allow-comment

外部CLI（`atk agents`・`atk wi`・`atk lane`）は子プロセスの代わりに応答を返す偽物へ差し替え、
Gitの照合は実際のリポジトリで行う。再起動の試験は実際の記録（`events.jsonl`）と`runner`の照会・実行の経路を通す。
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
    }
    return m.Lane(**{**values, **fields})


def state(item: m.Lane, **fields: typing.Any) -> m.LoopState:
    return m.LoopState(scheduler_id="x", lanes={item.lane_id: item}, **fields)


class Agents:
    """agents_serverの代わり。配送IDを受理と共に記録し、同じIDの再送は配送しない（送信先の契約）。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.accepted: list[str] = []
        self.status: str | None = "running"
        self.kill_code = 0
        self.calls: list[list[str]] = []
        self.crash_after_accept = False
        self.crash_before_accept = False

    def __call__(self, args: typing.Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        args = list(args)
        self.calls.append(args)
        if args[:2] == ["agents", "send-message"]:
            delivery_id = json.loads(args[3])["delivery_id"]
            if self.crash_before_accept:
                raise Crash
            if delivery_id in self.accepted:
                return self._ok({"delivery": "reply_duplicate", "label": "lane-01-x"})
            self.accepted.append(delivery_id)
            if self.crash_after_accept:
                raise Crash
            return self._ok({"delivery": "reply_started", "label": "lane-01-x"})
        if args[:2] == ["agents", "kill"]:
            if self.kill_code == 0:
                self.status = "interrupted"
            return subprocess.CompletedProcess(args, self.kill_code, "", "kill failed" if self.kill_code else "")
        if args[:2] == ["agents", "show"]:
            if self.status is None:
                return subprocess.CompletedProcess(args, 1, "", f"unknown session: {args[2]}")
            return self._ok({"status": self.status})
        return self._ok({})

    @staticmethod
    def _ok(payload: dict[str, typing.Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, json.dumps(payload), "")


class Crash(BaseException):
    """作用の成功と記録の間でスケジューラーが落ちたことを表す。  pyfltr: allow-comment"""


@pytest.fixture(name="agents")
def _agents(monkeypatch: pytest.MonkeyPatch) -> Agents:
    fake = Agents()
    monkeypatch.setattr(children, "atk", fake)
    monkeypatch.setattr(lanes, "_STOP_CONFIRM_SECONDS", 0.0)
    return fake


def send(effect_id: str = "9-1") -> m.SendToLane:
    return m.SendToLane(
        effect_id=effect_id,
        verb="統合許可",
        text="許可",
        delivery_id="lane-01-u-9-1",
        approved_head=HEAD,
        lane_id="lane-01",
        lane_uid="lane-01-u",
        generation=0,
    )


@pytest.mark.parametrize(("delivery", "ok"), [("reply_failed", False), ("reply_handoff_required", False)])
def test_undelivered_reply_is_not_a_success(agents: Agents, monkeypatch, delivery: str, ok: bool) -> None:
    monkeypatch.setattr(children, "atk", lambda *_a, **_k: Agents._ok({"delivery": delivery, "label": "x"}))
    assert lanes.execute(send(), state(lane()))[0] is ok


def test_permit_carries_the_delivery_id_and_the_approved_head(agents: Agents) -> None:
    assert lanes.execute(send(), state(lane())) == (True, "配送した（reply_started、配送ID lane-01-u-9-1）")
    arguments = json.loads(agents.calls[-1][3])
    assert arguments["delivery_id"] == "lane-01-u-9-1" and HEAD in arguments["supplement"]
    assert lanes.execute(send(effect_id="9-2"), state(lane()))[0] is True
    assert agents.accepted == ["lane-01-u-9-1"]


def test_effect_of_another_lane_or_generation_is_not_executed(agents: Agents) -> None:
    assert lanes.execute(send(), state(lane(uid="lane-01-new")))[0] is False
    assert lanes.execute(send(), state(lane(generation=1)))[0] is False
    assert agents.calls == []


def test_stop_succeeds_only_after_the_worker_has_ended(agents: Agents) -> None:
    stop = m.StopWorker(effect_id="e-1", **T)
    agents.kill_code = 1
    ok, detail = lanes.execute(stop, state(lane()))
    assert not ok and "止まっていない" in detail
    agents.status = None
    assert lanes.execute(stop, state(lane()))[0] is True
    agents.kill_code, agents.status = 0, "running"
    assert lanes.execute(stop, state(lane())) == (True, "担当の終了を確かめた（interrupted）")


def _queue(*rows: tuple[str, str], problems: tuple[str, ...] = ()) -> m.QueueSnapshot:
    return m.QueueSnapshot(
        rows=tuple(
            m.QueueRow(file=name, repo="r", type="AWI", state=value, ready=False, priority="normal", summary=name)
            for name, value in rows
        ),
        problems=problems,
    )


@pytest.mark.parametrize(
    ("code", "queue", "ok"),
    [
        (1, _queue(("w.md", "inbox")), True),
        (0, _queue(("w.md", "processing")), False),
        (0, _queue(problems=("private-notesを解決できない",)), False),
        (0, _queue(("other.md", "inbox")), False),
    ],
    ids=["再実行で既に戻っている", "終了0でも処理中のまま", "キューを読めない", "対象がキューに無い"],
)
def test_returning_wis_is_judged_by_the_queue(monkeypatch, agents: Agents, code: int, queue, ok: bool) -> None:
    monkeypatch.setattr(children, "atk", lambda args, **_k: subprocess.CompletedProcess(args, code, "", ""))
    monkeypatch.setattr(observe, "read_queue", lambda: queue)
    finish = m.FinishLane(effect_id="e-1", outcome="returned", **T)
    assert lanes.execute(finish, state(lane(phase=m.LanePhase.CLOSING, closing="returned")))[0] is ok


def _git(cwd: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_deleted_registration_converges_by_checking_the_resources(tmp_path: pathlib.Path, agents: Agents) -> None:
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
    finish = m.FinishLane(effect_id="e-1", outcome="adopted", **T)
    ok, detail = lanes.execute(finish, closing)
    assert not ok and "資源が残る" in detail
    _git(repo, "worktree", "remove", str(worktree))
    _git(repo, "branch", "-D", "lane-b")
    assert lanes.execute(finish, closing) == (True, "worktreeとbranchの消失を確かめた")
    assert not [call for call in agents.calls if call[:2] == ["lane", "delete"]]


def _runner(directory: pathlib.Path, before: m.LoopState) -> runner._Runner:  # pylint: disable=protected-access
    (directory / "base.json").write_text(json.dumps({"state": before.model_dump(mode="json"), "keys": {}}), encoding="utf-8")
    return runner._Runner(directory, selection=False)  # pylint: disable=protected-access


@pytest.mark.parametrize("stop_at", ["送信前", "開始の記録後・受理前", "受理直後", "受理したturnの終了後"])
def test_permit_is_delivered_exactly_once_wherever_the_scheduler_stopped(
    tmp_path: pathlib.Path, agents: Agents, stop_at: str
) -> None:
    effect = send()
    first = _runner(tmp_path, state(lane(), outbox={effect.effect_id: effect}))
    if stop_at != "送信前":
        # 担当のturnが動いていても、それは配送の証拠にしない。  # pyfltr: allow-comment
        before_accept = stop_at == "開始の記録後・受理前"
        agents.crash_before_accept, agents.crash_after_accept = before_accept, not before_accept
        with pytest.raises(Crash):
            first._execute()  # pylint: disable=protected-access
        agents.crash_before_accept = agents.crash_after_accept = False
        agents.status = "completed" if stop_at == "受理したturnの終了後" else "running"
    restarted = runner._Runner(tmp_path, selection=False)  # pylint: disable=protected-access
    restarted._reconcile()  # pylint: disable=protected-access
    restarted._execute()  # pylint: disable=protected-access
    assert agents.accepted == ["lane-01-u-9-1"]
    reopened = loop_store.Store(tmp_path)
    assert reopened.state.outbox == {} and reopened.state.inflight == {}
    assert not [call for call in agents.calls if call[:2] == ["agents", "show"]]
