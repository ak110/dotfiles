"""process-loopの重要経路を`atk wi process-loop`の公開コマンドから通す（一覧に載せた試験）。  pyfltr: allow-comment

スーパーバイザーの常駐（`run`）を実際のループで動かし、外部のagents_serverと`atk agents wait`の子だけを偽物に置き換える。
オーケストレーターの操作（`status`・2つ目の`run`・`tell`・`handoff`・`exec`・`stop`）は、オーケストレーターのturnの中にあたる偽物の送信の中から
同じ公開コマンドで呼ぶ。オーケストレーター（LLM）の判断はここで扱わず、スーパーバイザーとCLIの契約だけを確かめる。
"""

from __future__ import annotations

import json
import os
import pathlib
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.loop import (
    cli,
    intake_status,
    orchestrator_identity,
    orchestrator_status,
    place_status,
    publication_scope,
    runner,
    supervisor_drain,
    supervisor_records,
)
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._common import delegated_session, service_load, status_reader
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._testing.message_box_support import clone


class _Agents:
    """agents_serverの偽物。オーケストレーターのturnは送信の中で行い、送信の直後にturnを終える。  pyfltr: allow-comment"""

    def __init__(self, journal: list[dict[str, Any]]) -> None:
        self.supervisor_id = ""
        self.entries = journal
        self.launches: list[tuple[str, Mapping[str, Any]]] = []
        self.sent: list[tuple[str, str]] = []
        self.stopped: list[str] = []
        self.turns: list[Callable[[str], object]] = []
        self.remains = [supervisor_records.Remains(0)]
        self.disabled = 0

    def start(self, key: str, arguments: Mapping[str, Any]) -> supervisor_records.Launch:
        known = [k for k, _ in self.launches]
        if key not in known:
            self.launches.append((key, dict(arguments)))
        return supervisor_records.Launch("started", f"orch-{[k for k, _ in self.launches].index(key) + 1}")

    def stop(self, session_id: str) -> None:
        self.stopped.append(session_id)

    def info(self, session_id: str) -> sv.SessionInfo:
        return sv.SessionInfo("completed", 1000, 1_000_000)

    def send(self, session_id: str, text: str) -> str | None:
        self.sent.append((session_id, text))
        if self.turns:
            self.turns.pop(0)(session_id)
        return "reply_started"

    def send_wake(self, session_id: str, text: str, delivery_id: str) -> supervisor_records.WakeResult:
        del delivery_id
        return supervisor_records.wake_result(self.send(session_id, text))

    def wake_status(self, session_id: str, delivery_id: str) -> supervisor_records.WakeResult:
        return supervisor_records.WakeResult.UNCONFIRMED

    def release_predecessor(self, session_id: str) -> bool:
        self.stop(session_id)
        return True

    def take_over_children(self, predecessor: str) -> str | None:
        del predecessor
        return None

    def journal(self) -> Iterable[Mapping[str, Any]]:
        # 待機記録の行はスーパーバイザーの待機が案内した宛先を持つ。  pyfltr: allow-comment
        # スーパーバイザーの会話IDは起動後に決まるため、読む時に補う。  pyfltr: allow-comment
        supervisor = json.loads((runner.root() / "state.json").read_text(encoding="utf-8"))["supervisor_id"]
        return [{"recipient": supervisor, **entry} for entry in self.entries]

    def read_service_load(self) -> service_load.Snapshot | None:
        return None

    def registered_lanes(self) -> set[str] | None:
        return set()

    def audit_remotes(self) -> list[place_status.RemoteState]:
        return []

    def quota_pressed(self, now: float) -> bool:
        return False

    def publishing_place(self) -> bool:
        return True

    def start_command(self, ident: str, key: str, since: float) -> None:
        pass

    def command_result(self, ident: str) -> supervisor_records.CommandResult | supervisor_records.CommandState:
        return supervisor_records.CommandResult(False)

    def stop_command(self, ident: str) -> None:
        raise AssertionError(ident)

    def launch_status(self, key: str) -> supervisor_records.Launch:
        raise AssertionError(key)

    def drain_remains(self) -> supervisor_records.Remains:
        return self.remains.pop(0) if len(self.remains) > 1 else self.remains[0]

    def disable_service(self) -> str | None:
        self.disabled += 1
        return None

    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        raise AssertionError(title)

    def close_failure(self, proposal: str, name: str | None) -> None:
        pass


class _Waiter:
    process = None

    def __init__(self, log: pathlib.Path, *, status_host: str | None = None, retry_absent: bool = True) -> None:
        self.log = log
        self.status_host = status_host
        self.retry_absent = retry_absent

    def busy(self) -> bool:
        return False

    def exit_code(self) -> int | None:
        return None

    def poll(self, session_id: str, wanted: bool) -> bool:
        return False

    def close(self) -> None:
        pass


def _atk(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv)
    captured = capsys.readouterr()
    code = exc_info.value.code
    return (code if isinstance(code, int) else 1), captured.out + captured.err


@pytest.fixture(name="agents")
def _agents(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _Agents:
    body = tmp_path / "worker-result.md"
    body.write_text("続行できない区分: owner_input", encoding="utf-8")
    agents = _Agents(
        [
            {
                "seq": 1,
                "keys": ["end:worker-1:1:turn-1"],
                "row": {"session_id": "worker-1", "status": "completed", "agent_message_path": str(body)},
            }
        ]
    )

    def operations(directory: pathlib.Path) -> _Agents:
        del directory
        return agents

    monkeypatch.setattr(runner, "AgentsOperations", operations)
    monkeypatch.setenv(_private_notes.PRIVATE_NOTES_ENV, str(clone(tmp_path, "host")))
    monkeypatch.setattr(runner.sessions, "Waiter", _Waiter)
    monkeypatch.setattr(runner.children, "ensure_service", lambda session_id: None)
    monkeypatch.setattr(runner, "generation", lambda root: "gen-1")
    # 手元のdotfilesの公開中の配布物へ移らず、試験のコードのまま動かす。  # pyfltr: allow-comment
    monkeypatch.setattr(runner, "published_root", lambda running: None)
    monkeypatch.setattr(runner, "_TICK_SECONDS", 0.0)
    monkeypatch.setattr(runner, "_CHECK_SECONDS", 0.0)
    for name in (
        "AGENT_TOOLKIT_DELEGATED_SESSION",
        "AGENT_TOOLKIT_OWNER_SESSION",
        *delegated_session.CURRENT_CONVERSATION_ENVS,
    ):
        monkeypatch.delenv(name, raising=False)
    return agents


def test_run_starts_the_orchestrator_delivers_once_and_stops_at_the_turn_boundary(
    agents: _Agents, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """runがオーケストレーターを起動し、伝言と担当のturn終了を1通で1回だけ届ける。  pyfltr: allow-comment

    stopでturnの区切りに止まる。
    """
    code, out = _atk(["wi", "process-loop", "tell", "lane-01を先に統合する"], capsys)
    assert code == 0 and "このホストのスーパーバイザーは止まっている" in out and "private-notesへpushした" in out
    seen: dict[str, tuple[int, str]] = {}

    def first_turn(orchestrator_id: str) -> None:
        def load_root(owner: str) -> status_reader.SessionSnapshot:
            assert owner
            snapshot = status_reader.SessionSnapshot()
            snapshot.sessions[orchestrator_id] = {"status": "running"}
            return snapshot

        with monkeypatch.context() as patch:
            patch.setattr(orchestrator_status.status_reader, "load_root", load_root)
            seen["status"] = _atk(["wi", "process-loop", "status"], capsys)
        seen["second_run"] = _atk(["wi", "process-loop", "run"], capsys)
        seen["stop"] = _atk(["wi", "process-loop", "stop"], capsys)

    agents.turns.append(first_turn)
    code, out = _atk(["wi", "process-loop", "run"], capsys)

    assert code == 0 and "スーパーバイザーを止める" in out
    assert [key for key, _ in agents.launches] == ["orchestrator:0"]
    arguments = agents.launches[0][1]
    assert arguments["prompt"] == sv.BOOT_PROMPT and "`agent-toolkit:process-loop`" in arguments["prompt"]
    assert [session for session, _ in agents.sent] == ["orch-1"]
    text = agents.sent[0][1]
    assert "ユーザーの指示（/intervene経由）: lane-01を先に統合する" in text
    assert "担当 worker-1 のturnが終わった。状態 completed" in text
    assert (
        seen["status"][0] == 0
        and "スーパーバイザー: 稼働中" in seen["status"][1]
        and "オーケストレーター: orch-1（第1世代）、動作中（turnを実行中）" in seen["status"][1]
    )
    assert seen["second_run"][0] == 0 and "この起動は何もしない" in seen["second_run"][1]
    assert seen["stop"][0] == 0 and "停止を求めた" in seen["stop"][1]
    state = json.loads((runner.root() / "state.json").read_text(encoding="utf-8"))
    assert state["orchestrator"] == "orch-1" and state["pending"] == [] and state["ingested"] == 1
    assert len(state["messages_done"]) == 1
    assert agents.stopped == []


def test_drain_stops_the_run_after_the_work_and_the_next_run_starts_normally(
    agents: _Agents, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`stop --drain`は残る担当が終わるまで続けて自分で止まり、次の`run`は通常の巡回で始まる。  pyfltr: allow-comment"""
    monkeypatch.setattr(supervisor_drain, "CHECK_SECONDS", 0.0)
    agents.remains = [supervisor_records.Remains(1, ("動いている担当: レーン1",)), supervisor_records.Remains(0)]
    seen: list[tuple[int, str]] = []
    agents.turns.append(lambda _session: seen.append(_atk(["wi", "process-loop", "stop", "--drain"], capsys)))
    agents.turns.append(lambda _session: seen.append(_atk(["wi", "process-loop", "status", "--local"], capsys)))
    _atk(["wi", "process-loop", "tell", "lane-01を先に統合する"], capsys)

    code, out = _atk(["wi", "process-loop", "run"], capsys)

    assert code == 0 and "終了待ちの仕事が全て終わった" in out
    assert seen[0][0] == 0 and "終了待ちにした" in seen[0][1], seen
    assert "終了待ち: 新しい仕事を受け付けない" in seen[1][1]
    assert "ユーザーがこの場所を終了待ちにした" in agents.sent[1][1]
    assert agents.disabled == 1 and agents.stopped == ["orch-1"] and len(agents.launches) == 1
    assert not (runner.root() / "drain.json").exists()

    agents.turns.append(lambda _session: _atk(["wi", "process-loop", "stop"], capsys))
    _atk(["wi", "process-loop", "tell", "続ける"], capsys)
    code, _ = _atk(["wi", "process-loop", "run"], capsys)
    assert code == 0 and len(agents.launches) == 2 and "続ける" in agents.sent[-1][1]


def test_run_removes_the_legacy_records_and_keeps_the_current_ones(agents: _Agents, capsys: pytest.CaptureFixture[str]) -> None:
    """runの起動で旧方式のprocess-loopの記録が消え、現行の記録と旧スケジューラーのIDは残る。  pyfltr: allow-comment"""
    state_dir = runner.root().parent.parent
    loop = state_dir / "process-loop"
    for name in ("judgments", "reports", "requests", "responses", "inbox", "supervisor/inbox/sent"):
        (loop / name).mkdir(parents=True)
        (loop / name / "old.json").write_text("{}", encoding="utf-8")
    for name in ("events.jsonl", "cursor.json", "wait.log", "run.lock", "runner.json"):
        (loop / name).write_text("", encoding="utf-8")
    (loop / "state.json").write_text(json.dumps({"scheduler_id": "scheduler-1"}), encoding="utf-8")
    (state_dir / "process-loop-ownership" / "rounds").mkdir(parents=True)
    for name in ("process-loop.s7-trial1", "process-loop-predecessors"):
        (state_dir / name).mkdir()
    for name in ("alerts.log", "inspection.log", "review.log", "schedule-baseline.json", "schedule.json", "schedule.lock"):
        (state_dir / f"process-loop-{name}").write_text("", encoding="utf-8")
    current = [loop / "service.lock", loop / "lanes" / "lane-01" / "selection.yaml", loop / "publications" / "p" / "a.md"]
    for path in current:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    agents.turns.append(lambda session_id: _atk(["wi", "process-loop", "stop"], capsys))
    code, out = _atk(["wi", "process-loop", "run"], capsys)

    assert code == 0 and "スーパーバイザーを止める" in out
    assert sorted(path.name for path in loop.iterdir()) == ["lanes", "publications", "service.lock", "supervisor"]
    assert not [path.name for path in state_dir.iterdir() if path.name.startswith("process-loop") and path != loop]
    assert all(path.exists() for path in current)
    assert not (runner.root() / "inbox").exists(), "tellの旧受付箱も消す"
    state = json.loads((runner.root() / "state.json").read_text(encoding="utf-8"))
    assert state["legacy_scheduler_id"] == "scheduler-1"


def test_handoff_from_the_orchestrator_starts_a_successor_with_the_note(
    agents: _Agents, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """handoffで後任が起動して引き継ぎを受け取り、前任が止まる。  pyfltr: allow-comment

    今のオーケストレーターのatkの操作は、execを付けても付けなくてもスーパーバイザーの会話IDで動き、
    オーケストレーターでない会話の操作は自分の会話IDのまま動く。
    """
    note = tmp_path / "note.md"
    note.write_text("lane-02はCI待ち", encoding="utf-8")
    executed: list[tuple[list[str], dict[str, str]]] = []

    real_run = cli.subprocess.run

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        if argv[:1] == ["git"] or kwargs.get("cwd") is not None:
            # スーパーバイザーが共有の受付を取得するGitはそのまま実行する。  # pyfltr: allow-comment
            return real_run(argv, **kwargs)
        executed.append((argv, kwargs["env"]))
        return type("Completed", (), {"returncode": 0})()

    monkeypatch.setattr(orchestrator_identity.subprocess, "run", fake_run)
    results: dict[str, tuple[int, str]] = {}

    def predecessor_turn(session_id: str) -> None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session_id)
        monkeypatch.setenv("CLAUDECODE", "1")
        monkeypatch.setenv("CODEX_THREAD_ID", session_id)
        results["exec"] = _atk(["wi", "process-loop", "exec", "--", "lane", "list"], capsys)
        results["direct"] = _atk(["lane", "list"], capsys)
        results["handoff"] = _atk(["wi", "process-loop", "handoff", "--file", str(note)], capsys)
        report = tmp_path / "new.md"
        report.write_text("続行できない区分: owner_input\n気付いた改善点: 検査が遅い", encoding="utf-8")
        agents.entries.append(
            {
                "seq": 2,
                "keys": ["end:worker-2:1:turn-1"],
                "row": {"session_id": "worker-2", "status": "completed", "agent_message_path": str(report)},
            }
        )
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")

    def successor_turn(session_id: str) -> None:
        del session_id
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "not-the-orchestrator")
        results["other"] = _atk(["lane", "list"], capsys)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        results["stop"] = _atk(["wi", "process-loop", "stop"], capsys)

    agents.turns.extend([predecessor_turn, successor_turn])
    code, out = _atk(["wi", "process-loop", "run"], capsys)

    assert code == 0 and "スーパーバイザーを止める" in out, out
    assert all(results[name][0] == 0 for name in ("exec", "direct", "handoff", "other", "stop")), results
    supervisor_id = json.loads((runner.root() / "state.json").read_text(encoding="utf-8"))["supervisor_id"]
    assert [argv[-2:] for argv, _ in executed] == [["lane", "list"], ["lane", "list"]]
    assert all(env["CLAUDE_CODE_SESSION_ID"] == supervisor_id for _, env in executed)
    assert all(env.get("CLAUDECODE") == "1" and "CODEX_THREAD_ID" not in env for _, env in executed), (
        "エージェント種別の判定は呼出元のまま"
    )
    assert [key for key, _ in agents.launches] == ["orchestrator:0", "orchestrator:1"]
    assert [session for session, _ in agents.sent] == ["orch-1", "orch-2"]
    successor_text = agents.sent[1][1]
    assert "交代: 前任 orch-1 から引き継いだ（理由: オーケストレーターの求め）" in successor_text
    note_path = re.search(r"引き継ぎ（起動の依頼に載せた記録）: (\S+)", successor_text)
    assert note_path is not None and pathlib.Path(note_path.group(1)).read_text(encoding="utf-8") == "lane-02はCI待ち"
    assert "worker-2" in successor_text and intake_status.unsorted_count() == 1
    successor_prompt = agents.launches[1][1]["prompt"]
    assert "lane-02はCI待ち" in successor_prompt, "引き継ぎの全文を起動の依頼で渡す"
    assert "improvement-intake -- list" in successor_prompt and "処置済み" in successor_prompt
    assert agents.stopped == ["orch-1"]


def test_a_new_distribution_restarts_the_supervisor_through_the_launcher(
    agents: _Agents, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """配布物の世代が変わったら、スーパーバイザーは起動し直しの引数で自分を起動し直す。  pyfltr: allow-comment"""
    del agents
    generations = iter(["gen-1", "gen-2"])
    monkeypatch.setattr(runner, "generation", lambda root: next(generations))
    monkeypatch.setattr(runner, "_GENERATION_SECONDS", 0.0)
    restarted: list[list[str]] = []

    class Restarted(Exception):
        pass

    def fake_execv(path: str, argv: list[str]) -> None:
        restarted.append([path, *argv])
        raise Restarted

    monkeypatch.setattr(os, "execv", fake_execv)
    with pytest.raises(Restarted):
        atk.main(["wi", "process-loop", "run"])

    assert "配布物の世代がgen-1からgen-2へ変わったため起動し直す" in capsys.readouterr().out
    assert restarted and restarted[0][0] == runner.restart_argv(runner.children.PLUGIN_ROOT, [])[0]
    assert os.environ.pop(runner.RESTARTED_ENV) == "1"


def test_a_passed_release_cutoff_wakes_the_orchestrator(
    agents: _Agents, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """リリースの便の締切を過ぎたら、伝言が無くても締切を伝える。  pyfltr: allow-comment

    スーパーバイザーがオーケストレーターを起こす。
    """
    agents.entries.clear()
    monkeypatch.setattr(publication_scope, "release_due_here", lambda: True)
    monkeypatch.setattr(sv.process_loop_release, "release_cutoff", lambda now: (now, now + 3600))
    agents.turns.append(lambda session_id: _atk(["wi", "process-loop", "stop"], capsys))

    code, out = _atk(["wi", "process-loop", "run"], capsys)

    assert code == 0 and "スーパーバイザーを止める" in out
    assert len(agents.sent) == 1 and "リリースの便" in agents.sent[0][1] and "締切" in agents.sent[0][1]
    pointer = "agent-toolkit:process-wi/SKILL.md「公開の時機と単位（オーケストレーターの判断基準）」で、自動便は重ねない。"
    assert pointer in agents.sent[0][1]


def test_an_unfinished_stop_request_does_not_stop_the_next_run(
    agents: _Agents, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`stop`の後、turnの区切りの前にPCが再起動しても、次の`run`は動き続ける。  pyfltr: allow-comment"""
    agents.info = lambda session_id: sv.SessionInfo("running", 1000, 1_000_000)
    polls = 0
    poll = runner._Loop._poll_waiters  # noqa: SLF001

    def step(self: runner._Loop) -> bool:  # noqa: SLF001
        nonlocal polls
        polls += 1
        if polls == 5:
            _atk(["wi", "process-loop", "stop"], capsys)
        if polls in (10, 40):
            self._signal(15, None)  # noqa: SLF001
        return poll(self)

    monkeypatch.setattr(runner._Loop, "_poll_waiters", step)  # noqa: SLF001
    _atk(["wi", "process-loop", "run"], capsys)
    assert (runner.root() / "stop.json").exists()
    agents.info = lambda session_id: sv.SessionInfo(None)
    _, out = _atk(["wi", "process-loop", "run"], capsys)
    assert polls == 40 and "スーパーバイザーを止める\n" not in out.replace("SIGTERMを受けたためスーパーバイザーを止める\n", "")
