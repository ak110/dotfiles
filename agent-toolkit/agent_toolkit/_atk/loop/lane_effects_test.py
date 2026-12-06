"""レーンの操作の実行器が、未配送を成功にせず、実物と照合して再実行で同じ結果へ収束することを確かめる。  pyfltr: allow-comment

外部CLI（`atk agents`・`atk wi`・`atk lane`）は子プロセスの代わりに応答を返す偽物へ差し替え、
Gitの照合は実際のリポジトリで行う。再起動の試験は実際の記録（`events.jsonl`）と`runner`の実行の経路を通す。
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import threading
import time
import types
import typing

import pytest

from agent_toolkit._atk.loop import children, lanes, machine, observe, reports, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._testing.lane_agents_support import Agents
from agent_toolkit._testing.wi_entry_files import write_awi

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


@pytest.fixture(name="agents")
def _agents(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> Agents:
    fake = Agents(tmp_path / "server")
    monkeypatch.setattr(children, "atk", fake)
    monkeypatch.setattr(children, "ensure_service", lambda _session: None)
    monkeypatch.setattr(lanes, "lane_directory", lambda lane_id: tmp_path / "lanes" / lane_id)
    monkeypatch.setattr(lanes, "_fresh", lambda _lane: {"cwd": str(tmp_path), "subagent_md_path": "exec"})
    return fake


def _run(op: m.LaneOp, before: m.LoopState) -> tuple[str, str]:
    body = lanes.execute(op, before)
    return body.outcome, body.detail


def send() -> m.SendToLane:
    return m.SendToLane(order=PERMIT, **T)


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
    assert _run(send(), state(lane()))[0] == outcome


def test_permit_carries_the_delivery_id_and_the_approved_head(agents: Agents) -> None:
    outcome, detail = _run(send(), state(lane()))
    assert outcome == "ok" and "reply_started" in detail
    arguments = json.loads(agents.calls[-1][3])
    assert arguments["delivery_id"] == PERMIT.delivery_id and HEAD in arguments["supplement"]
    assert _run(send(), state(lane()))[0] == "ok"
    assert agents.accepted == [PERMIT.delivery_id]


def test_op_of_another_lane_or_generation_is_not_executed(agents: Agents) -> None:
    assert _run(send(), state(lane(uid="lane-01-new")))[0] == "failed"
    assert _run(send(), state(lane(generation=1)))[0] == "failed"
    assert agents.calls == []


def test_stop_succeeds_only_after_the_worker_has_ended(agents: Agents) -> None:
    stop = m.StopWorker(**T)
    agents.kill_code = 1
    outcome, detail = _run(stop, state(lane()))
    assert outcome == "failed" and "止まっていない" in detail
    agents.status["s-1"] = None
    assert _run(stop, state(lane()))[0] == "ok"
    agents.kill_code, agents.status["s-1"] = 0, "running"
    assert _run(stop, state(lane())) == ("ok", "担当の終了を確かめた: s-1（interrupted）")


def _queue(rows: dict[str, tuple[str, str | None]], problems: tuple[str, ...] = ()) -> m.QueueSnapshot:
    return m.QueueSnapshot(
        rows=tuple(
            m.QueueRow(file=name, repo="r", type="AWI", state=value, ready=False, priority="normal", summary=name, owner=owner)
            for name, (value, owner) in rows.items()
        ),
        problems=problems,
    )


class Queue:
    """WIキューの代わり。`return-to-inbox`は指定したWIを戻し、1件でも処理中でなければ全体を拒否する。  pyfltr: allow-comment

    行はWI名→（状態、処理中なら所有者の会話ID。リースが無いか読めなければNone）。
    """

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, rows: dict[str, tuple[str, str | None]], problems: tuple[str, ...] = ()
    ) -> None:
        self.rows = rows
        self.problems = problems
        self.returned: list[list[str]] = []
        monkeypatch.setattr(observe, "read_queue", lambda: _queue(self.rows, self.problems))
        monkeypatch.setattr(children, "atk", self)

    def __call__(self, args: typing.Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        names = list(args[2:])
        self.returned.append(names)
        if any(self.rows.get(name, ("", None))[0] != "processing" for name in names):
            return subprocess.CompletedProcess(list(args), 2, "", "processingに存在しない")
        self.rows.update(dict.fromkeys(names, ("inbox", None)))
        return subprocess.CompletedProcess(list(args), 0, "", "")


def _closing(*wis: str) -> m.LoopState:
    return state(lane(phase=m.LanePhase.CLOSING, closing="returned", wis=wis))


INBOX = ("inbox", None)
HELD = ("processing", "x")


def test_returning_wis_returns_only_those_still_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """再レビュー#3: 一部が既に受付にあっても、残りのWIだけを返して成功する。  pyfltr: allow-comment"""
    queue = Queue(monkeypatch, {"a.md": INBOX, "b.md": HELD})
    finish = m.FinishLane(outcome="returned", **T)
    assert _run(finish, _closing("a.md", "b.md"))[0] == "ok"
    assert queue.returned == [["b.md"]] and queue.rows == {"a.md": INBOX, "b.md": INBOX}
    assert _run(finish, _closing("a.md", "b.md"))[0] == "ok"
    assert queue.returned == [["b.md"]]


@pytest.mark.parametrize(
    ("other", "outcome", "named"),
    [(("processing", "s-other"), "ok", "別の担当が取得済み"), (("processing", None), "failed", "所有者不明の処理中")],
    ids=["別の担当が取得", "所有者不明"],
)
def test_returning_tells_a_wi_taken_by_another_from_one_whose_owner_is_unknown(
    monkeypatch: pytest.MonkeyPatch, other: tuple[str, str | None], outcome: str, named: str
) -> None:
    """再レビュー#4: 別の担当の取得は処置済み、所有者を読めない処理中は回収済みにせずWIを示す。  pyfltr: allow-comment"""
    queue = Queue(monkeypatch, {"a.md": HELD, "b.md": other})
    result, detail = _run(m.FinishLane(outcome="returned", **T), _closing("a.md", "b.md"))
    assert (result, queue.returned) == (outcome, [["a.md"]])
    assert named in detail and "b.md" in detail


@pytest.mark.parametrize(
    ("rows", "problems"),
    [({"w.md": INBOX}, ("private-notesを解決できない",)), ({"other.md": INBOX}, ())],
    ids=["キューを読めない", "対象がキューに無い"],
)
def test_returning_wis_fails_when_the_queue_cannot_confirm(monkeypatch, rows: dict, problems: tuple) -> None:
    Queue(monkeypatch, {} if problems else rows, problems)
    assert _run(m.FinishLane(outcome="returned", **T), _closing("w.md"))[0] == "failed"


@pytest.mark.parametrize("settled", ["adopted", "rejected", "hold"])
def test_returning_accepts_a_wi_the_worker_settled_with_its_integration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, settled: str
) -> None:
    """euryaleの試走: 担当が統合とともに採用したWIを、打ち切りの回収が処置先不明として失敗し続けた。  pyfltr: allow-comment

    WIは実物のprivate-notesの配置で終了状態にあり、キューには無い。返却はキューに残るWIだけに行う。
    """
    notes = tmp_path / "private-notes"
    write_awi(notes, "20261130-182214-001.md", state=settled)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    queue = Queue(monkeypatch, {"b.md": HELD})
    result, detail = _run(m.FinishLane(outcome="returned", **T), _closing("20261130-182214-001.md", "b.md"))
    assert (result, queue.returned) == ("ok", [["b.md"]])
    said = {"adopted": "担当が採用済み", "rejected": "担当が却下済み", "hold": "受付へ戻していない（再開は`atk wi unhold`）"}
    assert f"{said[settled]}: ['20261130-182214-001.md']" in detail and "受付へ戻した: ['b.md']" in detail


def test_returning_still_fails_for_a_wi_found_nowhere(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    notes = tmp_path / "private-notes"
    write_awi(notes, "20261130-000000-001.md", state="adopted")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    Queue(monkeypatch, {})
    result, detail = _run(m.FinishLane(outcome="returned", **T), _closing("20261130-182214-001.md"))
    assert result == "failed" and "キューに無い" in detail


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
        record_path=str(tmp_path / "gone.json"), repo_path=str(repo), worktree=str(worktree), branch="lane-b", ready=True
    )
    closing = state(lane(phase=m.LanePhase.CLOSING, closing="adopted", resources=resources))
    finish = m.FinishLane(outcome="adopted", **T)
    outcome, detail = _run(finish, closing)
    assert outcome == "failed" and "Gitのworktree登録" in detail and "branch" in detail
    _git(repo, "worktree", "remove", str(worktree))
    _git(repo, "branch", "-D", "lane-b")
    worktree.mkdir()
    outcome, detail = _run(finish, closing)
    assert outcome == "failed" and "実ディレクトリ" in detail and "Gitのworktree登録" not in detail
    worktree.rmdir()
    assert _run(finish, closing) == ("ok", "作業ツリーの実パス・Git登録・branchの消失を確かめた")
    assert not [call for call in agents.calls if call[:2] == ["lane", "delete"]]


@pytest.mark.parametrize("code", [1, 2], ids=["回収の判定で保持", "操作の失敗"])
def test_integrated_lane_closes_and_reports_resources_the_cleanup_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, code: int
) -> None:
    """統合済みで資源だけが残ったレーンは上申せずに閉じ、番号を予約したまま報告に載せる。  pyfltr: allow-comment"""
    record = tmp_path / "lanes" / "lane-01.json"
    record.parent.mkdir()
    record.write_text("{}", encoding="utf-8")
    reason = "Gitの無視対象または新たな変更がある: notes.txt"
    output = json.dumps({"removed": [], "retained": [{"record_path": str(record), "reason": reason}]}, ensure_ascii=False)
    calls: list[list[str]] = []

    def delete(args: typing.Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        if code == 2:
            return subprocess.CompletedProcess(list(args), 2, "", "失敗: 所有記録を読めない")
        return subprocess.CompletedProcess(list(args), 1, output + "\n", "警告: 未回収のレーン資源を保持した")

    monkeypatch.setattr(children, "atk", delete)
    monkeypatch.setattr(lanes.lane_records, "session_directory", lambda _session: record.parent)
    resources = m.LaneResources(record_path=str(record), repo_path="/repo", worktree="/wt", branch="b", ready=True)
    closing = state(lane(phase=m.LanePhase.CLOSING, closing="adopted", stopped=True, resources=resources))
    body = lanes.execute(m.FinishLane(outcome="adopted", **T), closing)
    after = machine.step(closing, m.Event(seq=1, at=NOW, key="k", body=body)).state

    assert calls == [["lane", "delete", "--session-id", "x", "--lane", "lane-01"]]
    if code == 2:
        assert body.outcome == "failed" and "lane-01" in after.lanes
        return
    assert (body.outcome, body.detail) == ("retained", reason)
    assert "lane-01" not in after.lanes and not after.escalations and not after.judgments
    assert after.closed_lanes[-1].outcome == "adopted"
    assert after.retained["lane-01"].cleanup == reason
    report = reports.build_report(after, report_id="r", kind="periodic", since=NOW - 1, now=NOW)
    assert f"- lane-01: {reason}（{record}）" in reports.render_markdown(report)


def _runner(directory: pathlib.Path, before: m.LoopState) -> runner._Runner:  # pylint: disable=protected-access
    (directory / "base.json").write_text(json.dumps({"state": before.model_dump(mode="json"), "keys": {}}), encoding="utf-8")
    return runner._Runner(directory)  # pylint: disable=protected-access


def _settle(scheduler: runner._Runner) -> None:  # pylint: disable=protected-access
    """runnerと同じく操作を仕事にし、終わりを待って畳み込むことを、操作が尽きるまで繰り返す。  pyfltr: allow-comment"""
    for _ in range(20):
        scheduler._execute(NOW)  # pylint: disable=protected-access
        if scheduler.jobs.idle():
            return
        scheduler.jobs.settle()
        scheduler.jobs.harvest()
    raise AssertionError("レーンの操作が収束しない")


def test_runner_retries_the_kept_cleanup_and_frees_the_number_once_the_registration_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    record = tmp_path / "lane-01.json"
    record.write_text("{}", encoding="utf-8")
    calls: list[list[str]] = []

    def delete(args: typing.Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        record.unlink()
        return subprocess.CompletedProcess(list(args), 0, "{}", "")

    monkeypatch.setattr(children, "atk", delete)
    monkeypatch.setattr(runner.sessions, "gone", lambda _state, _now: [])
    monkeypatch.setattr(runner.sessions, "ended", lambda _state, cursor: ([], cursor))
    kept = m.RetainedLane(lane_id="lane-01", uid="u", record_path=str(record), at=NOW, cleanup="生成物")
    returned = m.RetainedLane(lane_id="lane-02", uid="v", record_path=str(tmp_path / "lane-02.json"), at=NOW)
    (tmp_path / "lane-02.json").write_text("{}", encoding="utf-8")
    store = tmp_path / "store"
    store.mkdir()
    scheduler = _runner(store, m.LoopState(scheduler_id="x", retained={"lane-01": kept, "lane-02": returned}))
    scheduler._lanes(NOW)  # pylint: disable=protected-access
    scheduler.jobs.settle()
    scheduler.jobs.harvest()
    assert calls == [["lane", "delete", "--session-id", "x", "--lane", "lane-01"]]
    scheduler.sessions_checked_at = 0.0
    scheduler._lanes(NOW + 1)  # pylint: disable=protected-access
    assert set(scheduler.store.state.retained) == {"lane-02"}
    scheduler.jobs.close(1.0)


def _crash(scheduler: runner._Runner) -> None:  # pylint: disable=protected-access
    """操作の途中でスケジューラーが落ちる。仕事は結果を残さず、結果の記録（続き）は動かない。  pyfltr: allow-comment"""
    scheduler._execute(NOW)  # pylint: disable=protected-access
    scheduler.jobs.settle()
    seq = scheduler.store.state.last_seq
    scheduler.jobs.harvest()
    assert scheduler.store.state.last_seq == seq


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
        _crash(first)
        agents.crash = None
    restarted = runner._Runner(tmp_path)  # pylint: disable=protected-access
    restarted._reconcile()  # pylint: disable=protected-access
    _settle(restarted)
    assert agents.accepted == [PERMIT.delivery_id]
    order = loop_store.Store(tmp_path).state.lanes["lane-01"].order
    assert order is not None
    # 受理と確定の間で落ちた配送は結果不明として保留し、再送しない（相の期限でエスカレーションする）。  # pyfltr: allow-comment
    assert (order.delivered_to, order.unconfirmed_to) == (("s-1", None) if delivered else (None, "s-1"))


RESOURCES = m.LaneResources(record_path="/r.json", repo_path="/repo", worktree="/wt", branch="b", ready=True)


def _launching() -> m.LoopState:
    return state(lane(phase=m.LanePhase.LAUNCHING, session_id=None, order=None, leased=True, resources=RESOURCES))


def _lost_reply(directory: pathlib.Path, agents: Agents, before: m.LoopState) -> None:
    """起動を受け付けて担当が動き出した後、結果を記録する前にスケジューラーが落ちる。  pyfltr: allow-comment"""
    agents.crash = "起動の後・スケジューラーの記録前"
    _crash(_runner(directory, before))
    agents.crash = None


def test_restarted_start_finds_the_worker_whose_launch_reply_was_lost(tmp_path: pathlib.Path, agents: Agents) -> None:
    """再レビュー#1: 起動の応答を失っても、同じ要求IDの記録から担当を特定し、二人目を起動しない。  pyfltr: allow-comment"""
    store = tmp_path / "store"
    store.mkdir()
    _lost_reply(store, agents, _launching())
    assert agents.started == ["s-2"]
    _settle(runner._Runner(store))  # pylint: disable=protected-access
    adopted = loop_store.Store(store).state.lanes["lane-01"]
    assert (adopted.phase, adopted.session_id, adopted.launches) == (m.LanePhase.PLANNING, "s-2", 1)
    assert agents.started == ["s-2"]


def test_abandoning_after_a_lost_launch_reply_stops_the_unrecorded_worker(
    tmp_path: pathlib.Path, agents: Agents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#1: 記録前に起動した担当がいる間に打ち切っても、その担当を止めてからWIを返す。  pyfltr: allow-comment"""
    store = tmp_path / "store"
    store.mkdir()
    _lost_reply(store, agents, _launching())
    closing = (
        loop_store.Store(store)
        .state.lanes["lane-01"]
        .model_copy(update={"phase": m.LanePhase.CLOSING, "closing": "returned", "generation": 1})
    )
    monkeypatch.setattr(observe, "read_queue", lambda: _queue({"w.md": INBOX}))
    aborted = tmp_path / "aborted"
    aborted.mkdir()
    _settle(_runner(aborted, state(closing)))
    assert ["agents", "kill", "--arguments", json.dumps({"session_id": "s-2"})] in agents.calls
    assert agents.status["s-2"] == "interrupted"
    after = loop_store.Store(aborted).state
    assert "lane-01" not in after.lanes and after.closed_lanes[-1].outcome == "returned"


def test_restarted_handoff_finds_the_successor_whose_reply_was_lost(tmp_path: pathlib.Path, agents: Agents) -> None:
    """再レビュー#1: 引き継ぎの応答を失っても、前任ごとの記録から後任を特定し、二人目を起動しない。  pyfltr: allow-comment"""
    store = tmp_path / "store"
    store.mkdir()
    agents.status["s-1"] = "interrupted"
    ended = state(lane(phase=m.LanePhase.IMPLEMENTING, order=None, session_ended=True, resources=RESOURCES))
    _lost_reply(store, agents, ended)
    _settle(runner._Runner(store))  # pylint: disable=protected-access
    adopted = loop_store.Store(store).state.lanes["lane-01"]
    assert (adopted.session_id, adopted.session_ended, agents.started) == ("s-2", False, ["s-2"])


def test_a_refused_launch_is_retried_under_a_new_request(tmp_path: pathlib.Path, agents: Agents) -> None:
    """起動の失敗を記録で確かめた時だけ、次の起動を新しい要求IDにする。  pyfltr: allow-comment"""
    store = tmp_path / "store"
    store.mkdir()
    agents.launch_fails = 1
    first = _runner(store, _launching())
    _settle(first)
    retried = first.store.state.lanes["lane-01"]
    assert (retried.phase, retried.launches, retried.session_id) == (m.LanePhase.PLANNING, 2, "s-2")
    submitted = [json.loads(pathlib.Path(call[3]).read_text("utf-8")) for call in agents.calls if call[1] == "start-submit"]
    assert len({item["request_id"] for item in submitted}) == 2 and agents.started == ["s-2"]


def _two_lanes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, waiting: m.Lane) -> runner._Runner:  # pylint: disable=protected-access
    """`waiting`のレーンと、統合許可が未配送のlane-02を持つスケジューラー。周期の外部の観測は止める。  pyfltr: allow-comment"""
    permit = PERMIT.model_copy(update={"delivery_id": "lane-02-u-g0-order"})
    other = lane(lane_id="lane-02", uid="lane-02-u", session_id="s-9", order=permit, resources=RESOURCES, integration=True)
    before = m.LoopState(
        scheduler_id="x",
        lanes={item.lane_id: item for item in (waiting, other)},
        last_report_at=NOW,
        capacity=m.Capacity(evaluated_at=NOW),
    )
    store = tmp_path / "store"
    store.mkdir()
    scheduler = _runner(store, before)
    monkeypatch.setattr(children, "agents_server", lambda: types.SimpleNamespace(journal=lambda _scheduler: []))
    monkeypatch.setattr(runner.judgment_runs, "finished", lambda _state, _now: [])
    scheduler.observed_at = NOW
    scheduler.sessions_checked_at = NOW
    return scheduler


def _abort(scheduler: runner._Runner, request_id: str) -> None:  # pylint: disable=protected-access
    abort = m.InboxRequest(request_id=request_id, at=NOW, kind="abort")
    (scheduler.store.inbox / f"{request_id}.json").write_text(abort.model_dump_json(), encoding="utf-8")


def _timed_cycle(scheduler: runner._Runner, now: float) -> None:  # pylint: disable=protected-access
    """周期を1回回す。周期は仕事を受け付けるだけで外部の完了を待たないので、すぐ戻る。  pyfltr: allow-comment"""
    started = time.monotonic()
    scheduler.cycle(now)
    assert time.monotonic() - started < 5.0


def _wait_until_done(scheduler: runner._Runner, key: str) -> None:  # pylint: disable=protected-access
    """仕事が終わるまで待つ。鍵は次の周期が結果を畳み込むまで予約されたままである。  pyfltr: allow-comment"""
    scheduler.jobs.settle(key, timeout=10)


def test_a_pending_handoff_does_not_hold_the_cycle_for_other_lanes_or_requests(
    tmp_path: pathlib.Path, agents: Agents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#3: 後任の起動が終わらない間も、別レーンへ配送し、打ち切りの要求を受ける。  pyfltr: allow-comment"""
    agents.hold_handoff = True
    agents.status.update({"s-1": "interrupted", "s-9": "running"})
    waiting = lane(phase=m.LanePhase.IMPLEMENTING, order=None, session_ended=True, resources=RESOURCES)
    scheduler = _two_lanes(tmp_path, monkeypatch, waiting)
    _abort(scheduler, "q1")
    _timed_cycle(scheduler, NOW)
    for key in ("lane:lane-01-u", "lane:lane-02-u"):
        _wait_until_done(scheduler, key)
    _timed_cycle(scheduler, NOW + 1)
    after = scheduler.store.state
    assert after.mode == "draining"
    assert after.lanes["lane-02"].order is not None and after.lanes["lane-02"].order.delivered_to == "s-9"
    held = after.lanes["lane-01"]
    assert held.launch_pending_since is not None and held.session_id == "s-1" and held.session_ended
    submitted = [call for call in agents.calls if call[:2] == ["agents", "start-submit"]]
    assert len(submitted) == 1 and ["agents", "start"] not in [call[:2] for call in agents.calls]


def test_a_kill_waiting_for_the_worker_to_end_does_not_hold_the_cycle_for_other_lanes_or_late_requests(
    tmp_path: pathlib.Path, agents: Agents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#7: killが担当の終了を待ち続ける間も、別レーンへ配送し後着の打ち切りを取り込む。  pyfltr: allow-comment"""
    agents.kill_released = threading.Event()
    agents.status["s-9"] = "running"
    stopping = lane(phase=m.LanePhase.CLOSING, closing="returned", order=None, generation=1, resources=RESOURCES)
    scheduler = _two_lanes(tmp_path, monkeypatch, stopping)
    monkeypatch.setattr(observe, "read_queue", lambda: _queue({"w.md": INBOX}))
    try:
        _timed_cycle(scheduler, NOW)
        _wait_until_done(scheduler, "lane:lane-02-u")
        assert scheduler.jobs.busy("lane:lane-01-u")
        _abort(scheduler, "q-late")
        _timed_cycle(scheduler, NOW + 1)
        during = scheduler.store.state
        assert during.mode == "draining"
        assert during.lanes["lane-02"].order is not None and during.lanes["lane-02"].order.delivered_to == "s-9"
        assert not during.lanes["lane-01"].stopped and scheduler.jobs.busy("lane:lane-01-u")
        # killの仕事は受け付け済みでも、別スレッドが呼び出しを記録するまで遅れうる。  pyfltr: allow-comment
        deadline = time.monotonic() + 10
        while ["agents", "kill"] not in [call[:2] for call in agents.calls] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert [call[:2] for call in agents.calls].count(["agents", "kill"]) == 1
    finally:
        agents.kill_released.set()
    _wait_until_done(scheduler, "lane:lane-01-u")
    _timed_cycle(scheduler, NOW + 2)
    assert agents.status["s-1"] == "interrupted"
    assert scheduler.store.state.lanes["lane-01"].stopped or "lane-01" not in scheduler.store.state.lanes
