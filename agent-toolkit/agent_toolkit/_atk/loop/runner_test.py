"""常駐スケジューラーの前景の実行を確かめる。  pyfltr: allow-comment

配布物の世代の変化で通常のランチャー経由で起動し直すことを、Gitの作業ツリーとexecの引数で確かめる。
仕事の結果を畳み込むまで同じ作用を受け付け直さないことと、停止の後始末（作用を終えてから終わる、仕事の子を止める）を
実物の`_Runner`・`jobs.Jobs`・子プロセスで確かめる。
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import sys
import threading
import time
import typing

import psutil
import pytest

from agent_toolkit._atk.loop import checks, children, effects, publications, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git


@pytest.fixture(name="distribution")
def _distribution(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = init_repository(
        tmp_path / "dist",
        files={
            ".claude-plugin/plugin.json": json.dumps({"version": "2.0.0"}),
            "scripts/launch.py.lock": "a==1\n",
            "agent_toolkit/code.py": "x = 1\n",
        },
        commit_message="init",
    )
    monkeypatch.setattr(runner, "_ROOT", root)
    return root


def test_generation_changes_with_the_code_or_the_dependencies_even_without_a_version_bump(distribution: pathlib.Path) -> None:
    first = runner.generation(distribution)
    (distribution / "agent_toolkit/code.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(distribution, "code")
    code_changed = runner.generation(distribution)
    assert code_changed != first and code_changed.endswith(first.rsplit("+", 1)[1])
    (distribution / "scripts/launch.py.lock").write_text("a==2\n", encoding="utf-8")
    commit_all(distribution, "deps")
    assert runner.generation(distribution).rsplit("+", 1)[1] != first.rsplit("+", 1)[1]


def test_generation_of_a_distribution_outside_git_changes_with_the_code_of_the_same_version(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "cache" / "2.0.0"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin/plugin.json").write_text(json.dumps({"version": "2.0.0"}), encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts/launch.py.lock").write_text("a==1\n", encoding="utf-8")
    (root / "agent_toolkit").mkdir()
    (root / "agent_toolkit/code.py").write_text("x = 1\n", encoding="utf-8")
    first = runner.generation(root)
    (root / "agent_toolkit/code.py").write_text("x = 2\n", encoding="utf-8")
    assert runner.generation(root) != first
    (root / "agent_toolkit/code.py").write_text("x = 1\n", encoding="utf-8")
    assert runner.generation(root) == first


def test_restart_goes_through_the_launcher_and_is_not_repeated_for_a_target_it_could_not_load(
    distribution: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner.loop_store, "root", lambda: tmp_path / "state")
    monkeypatch.setattr(runner.legacy, "running", lambda: ([], []))
    executed: list[list[str]] = []
    monkeypatch.setattr(runner.os, "execv", lambda path, argv: executed.append([path, *argv]))
    monkeypatch.setattr(runner.sys, "argv", ["/x/agent_toolkit/atk.py", "wi", "process-loop", "run"])
    before = runner.generation(distribution)
    (distribution / "agent_toolkit/code.py").write_text("x = 3\n", encoding="utf-8")
    commit_all(distribution, "code")
    target = runner.generation(distribution)

    def loop(self: runner._Runner) -> int:  # pylint: disable=protected-access
        assert self.generation == target
        self.generation = before
        self.generation_checked_at = 0
        assert self._restart_due()  # pylint: disable=protected-access
        return 0

    monkeypatch.setattr(runner._Runner, "loop", loop)  # pylint: disable=protected-access
    monkeypatch.setenv(runner.RESTARTED_ENV, "")
    monkeypatch.delenv(runner.RESTARTED_ENV)
    assert runner.run() == 0
    ((path, *argv),) = executed
    if os.name != "nt":
        assert path == argv[0] == str(distribution / "scripts" / "atk")
    assert argv[-3:] == ["wi", "process-loop", "run"]
    assert json.loads(os.environ[runner.RESTARTED_ENV]) == {"from": before, "to": target}

    # 後継が目標の世代を読み込めなかった時は、同じ目標へ起動し直さない。  # pyfltr: allow-comment
    monkeypatch.setattr(runner, "generation", lambda root: before)
    restarted = runner._Runner(tmp_path / "state", restarted_from=before, restart_target=target)  # pylint: disable=protected-access
    monkeypatch.setattr(runner, "generation", lambda root: target)
    restarted.generation_checked_at = 0
    assert restarted.refused == target and not restarted._restart_due()  # pylint: disable=protected-access
    monkeypatch.setattr(runner, "generation", lambda root: "newer")
    restarted.generation_checked_at = 0
    assert restarted._restart_due() and restarted.restart_to == "newer"  # pylint: disable=protected-access


def _scheduler(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, **fields: typing.Any) -> runner._Runner:  # pylint: disable=protected-access
    """外部の観測を次の周期まで起こさないスケジューラー。シグナルの登録は試験のプロセスへ残さない。  pyfltr: allow-comment"""
    later = time.time() + 3600
    before = m.LoopState(scheduler_id="x", last_report_at=time.time(), capacity=m.Capacity(evaluated_at=later), **fields)
    directory = tmp_path / "store"
    directory.mkdir()
    (directory / "base.json").write_text(json.dumps({"state": before.model_dump(mode="json"), "keys": {}}), encoding="utf-8")
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(children, "agents_server", lambda: type("Journal", (), {"journal": staticmethod(lambda _s: [])})())
    scheduler = runner._Runner(directory)  # pylint: disable=protected-access
    scheduler.observed_at = scheduler.sessions_checked_at = scheduler.pruned_at = later
    return scheduler


def test_alert_checks_every_30_minutes_and_review_batch_every_3_hours_counted_from_start(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scheduler = _scheduler(tmp_path, monkeypatch)
    launched: list[str] = []
    monkeypatch.setattr(checks, "launch_alert_checks", lambda: launched.append("alert") or 1)
    monkeypatch.setattr(checks, "launch_review_batch", lambda _cwd: launched.append("review") or True)
    start = scheduler.started_at
    steps: list[set[str]] = []
    for elapsed in (0, 1799, 1800, 3599, 3600, 5400, 7200, 9000, 10799, 10800, 12600, 21599, 21600):
        launched.clear()
        scheduler._checks(start + elapsed)  # pylint: disable=protected-access
        scheduler.jobs.settle()
        scheduler.jobs.harvest()
        steps.append(set(launched))
    alert, review, both = {"alert"}, {"review"}, {"alert", "review"}
    assert steps == [set(), set(), alert, set(), alert, alert, alert, alert, set(), both, alert, alert, review]


def _notify(effect_id: str, title: str) -> m.Notify:
    return m.Notify(effect_id=effect_id, report_id="r0", title=title)


def test_a_notify_that_finished_before_its_result_is_folded_is_not_sent_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#8-1: 周期の`harvest`の直後に終わった通知を、結果の畳み込みまで受け付け直さない。  pyfltr: allow-comment"""
    scheduler = _scheduler(tmp_path, monkeypatch, outbox={"n0": _notify("n0", "通知")})
    sent: list[threading.Thread] = []
    gate = threading.Event()

    def notify(_effect: m.Notify, _store: loop_store.Store) -> tuple[bool, str]:
        sent.append(threading.current_thread())
        gate.wait(10)
        return True, "送った"

    monkeypatch.setattr(effects, "_notify", notify)
    scheduler._effects()  # pylint: disable=protected-access
    gate.set()
    scheduler.jobs.settle("effects")
    scheduler._effects()  # pylint: disable=protected-access
    assert len(sent) == 1 and sent[0] is not threading.current_thread()
    scheduler.jobs.harvest()
    assert "n0" not in scheduler.store.state.inflight and "n0" not in scheduler.store.state.outbox
    scheduler._effects()  # pylint: disable=protected-access
    assert len(sent) == 1


@pytest.mark.timeout(60)
def test_a_requested_stop_writes_the_stop_report_after_a_pending_notify_before_ending(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#8-3: 先に積まれた通知が仕事に残っていても、停止の報告と通知を終えてから終わる。  pyfltr: allow-comment"""
    scheduler = _scheduler(tmp_path, monkeypatch, mode="draining", outbox={"n0": _notify("n0", "先の通知")})
    titles: list[str] = []
    release = threading.Event()
    seen: dict[str, bool] = {}

    def notify(effect: m.Notify, _store: loop_store.Store) -> tuple[bool, str]:
        titles.append(effect.title)
        if effect.effect_id == "n0":
            release.wait(10)
        return True, "送った"

    def hold_then_release() -> None:
        deadline = time.monotonic() + 10
        while not titles and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.3)
        seen["stopped_before_release"] = any(scheduler.store.reports.glob("*-stopped.json"))
        release.set()

    monkeypatch.setattr(effects, "_notify", notify)
    helper = threading.Thread(target=hold_then_release)
    helper.start()
    assert scheduler.loop() == 0
    helper.join(10)
    after = loop_store.Store(scheduler.directory).state
    assert after.mode == "stopped" and not after.outbox and not after.inflight
    assert seen == {"stopped_before_release": False}
    assert any(scheduler.store.reports.glob("*-stopped.json"))
    assert titles == ["先の通知", "process-loopが停止した"]


@pytest.mark.timeout(60)
def test_a_stop_signal_cancels_and_reaps_the_child_of_a_running_job(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """再レビュー#8-3: 停止の信号で受付を閉じ、仕事の中のatkの子を上限内に止めて回収してから終わる。  pyfltr: allow-comment"""
    scheduler = _scheduler(tmp_path, monkeypatch)
    marker = f"loop-stop-{os.getpid()}-{time.monotonic_ns()}"
    monkeypatch.setattr(children, "argv", lambda _args: [sys.executable, "-c", "import time; time.sleep(60)", marker])
    assert scheduler.jobs.submit("lane:x", lambda: children.atk(["x"], session_id=None, timeout=120), lambda _r: None)
    found: list[psutil.Process] = []

    def signal_when_started() -> None:
        deadline = time.monotonic() + 20
        while not found and time.monotonic() < deadline:
            found.extend(child for child in psutil.Process().children(recursive=True) if marker in child.cmdline())
            time.sleep(0.05)
        scheduler._signal()  # pylint: disable=protected-access

    helper = threading.Thread(target=signal_when_started)
    helper.start()
    started = time.monotonic()
    assert scheduler.loop() == 0
    elapsed = time.monotonic() - started
    helper.join(10)
    assert found, "仕事の子が起動しなかった"
    assert elapsed < runner.STOP_JOBS_SECONDS + 20
    assert not found[0].is_running()
    assert not [thread for thread in threading.enumerate() if thread.name == "loop-job lane:x"]
    assert not scheduler.jobs.submit("lane:y", lambda: None, lambda _r: None)
    assert "終わらない仕事" not in capsys.readouterr().out


def _exited(process: psutil.Process) -> bool:
    """終了したか。CIのコンテナーのinitはzombieを回収しないので、zombieは終了とする。  pyfltr: allow-comment"""
    try:
        return process.status() == psutil.STATUS_ZOMBIE and process.num_threads() <= 1
    except psutil.NoSuchProcess:
        return True


@pytest.mark.timeout(60)
def test_a_stop_signal_reaps_a_hung_git_of_the_publication_check_with_its_descendants(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#9-2: 公開観測の`git ls-remote`が保留しても、停止の信号でgitと子孫を止めてから戻る。  pyfltr: allow-comment

    `loop`が戻った後に`run`が`run.lock`を放すので、戻った時点でgitとその子（ssh役）・孫が残っていないことを確かめる。
    """
    scheduler = _scheduler(tmp_path, monkeypatch)
    repo = init_repository(tmp_path / "repo")
    run_git(repo, "remote", "add", "hang", "ssh://hang.invalid/repo")
    marker = f"loop-git-{os.getpid()}-{time.monotonic_ns()}"
    hang = tmp_path / "hang.py"
    hang.write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', '{marker}-grandchild'])\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_SSH_COMMAND", f"{sys.executable} {hang} {marker}-ssh")
    assert scheduler.jobs.submit(
        "publication:x",
        lambda: publications._remote_tip(repo, "hang", "refs/heads/main"),  # pylint: disable=protected-access
        lambda _r: None,
    )
    found: dict[str, psutil.Process] = {}

    def signal_when_hung() -> None:
        deadline = time.monotonic() + 20
        while len(found) < 3 and time.monotonic() < deadline:
            for child in psutil.Process().children(recursive=True):
                with contextlib.suppress(psutil.Error):
                    line = " ".join(child.cmdline())
                    if "ls-remote" in line and child.name().startswith("git"):
                        found.setdefault("git", child)
                    elif f"{marker}-grandchild" in line:
                        found.setdefault("grandchild", child)
                    elif f"{marker}-ssh" in line:
                        found.setdefault("ssh", child)
            time.sleep(0.05)
        scheduler._signal()  # pylint: disable=protected-access

    helper = threading.Thread(target=signal_when_hung)
    helper.start()
    started = time.monotonic()
    assert scheduler.loop() == 0
    elapsed = time.monotonic() - started
    helper.join(10)
    assert set(found) == {"git", "ssh", "grandchild"}, f"gitの子孫が起動しなかった: {sorted(found)}"
    assert elapsed < runner.STOP_JOBS_SECONDS + 20
    assert [name for name, process in found.items() if not _exited(process)] == []
    assert not [thread for thread in threading.enumerate() if thread.name == "loop-job publication:x"]


@pytest.mark.timeout(60)
def test_a_generation_change_restarts_within_cycles_while_a_lane_turn_wait_and_periodic_jobs_continue(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """担当のturn終了待ちと周期ごとの観測・照会が続いても、世代が変われば数周期で起動し直す。  pyfltr: allow-comment

    turn終了待ちは`atk agents wait`の子である。
    euryaleの試走で、観測と担当の照会の仕事が世代の確認と同じ周期に毎回受け付けられ、起動し直しが起きなかった。
    """
    now = time.time()
    lane = m.Lane(
        lane_id="lane-01",
        uid="lane-01-1",
        repo=str(tmp_path),
        wis=("w1",),
        phase=m.LanePhase.IMPLEMENTING,
        phase_since=now,
        created_at=now,
        session_id="worker",
        leased=True,
    )
    scheduler = _scheduler(tmp_path, monkeypatch, lanes={"lane-01": lane})
    scheduler.observed_at = scheduler.sessions_checked_at = 0.0
    monkeypatch.setattr(runner, "CYCLE_SECONDS", 0.5)
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.05)
    marker = f"loop-wait-{os.getpid()}-{time.monotonic_ns()}"
    monkeypatch.setattr(children, "argv", lambda _args: [sys.executable, "-c", "import time; time.sleep(60)", marker])

    def slow(value: typing.Any) -> typing.Callable[..., typing.Any]:
        def call(*_args: typing.Any, **_kwargs: typing.Any) -> typing.Any:
            time.sleep(0.2)
            return value

        return call

    monkeypatch.setattr(runner.observe, "service_versions", slow(()))
    monkeypatch.setattr(runner.observe, "observe", slow(None))
    monkeypatch.setattr(runner.sessions, "status", slow("running"))
    monkeypatch.setattr(runner.lane_rules, "lane_op", lambda _lane: None)
    monkeypatch.setattr(runner, "generation", lambda _root: "next")
    waits: list[psutil.Process] = []

    def give_up() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not scheduler.stop.is_set():
            if not waits:
                waits.extend(child for child in psutil.Process().children(recursive=True) if marker in child.cmdline())
            time.sleep(0.05)
        scheduler._signal()  # pylint: disable=protected-access

    helper = threading.Thread(target=give_up, daemon=True)
    helper.start()
    started = time.monotonic()
    assert scheduler.loop() == 0
    elapsed = time.monotonic() - started
    scheduler.stop.set()
    helper.join(10)
    assert waits, "担当のturn終了待ちの子が起動しなかった"
    assert scheduler.restart_to == "next", f"{elapsed:.1f}秒で起動し直さなかった"
    assert elapsed < 10 * runner.CYCLE_SECONDS
    assert all(_exited(process) for process in waits)
