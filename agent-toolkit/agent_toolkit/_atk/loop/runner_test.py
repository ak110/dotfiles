from __future__ import annotations

import contextlib
import json
import os
import pathlib
import subprocess
import sys
import time
import types
from typing import Any, cast
from unittest.mock import Mock

import pytest

from agent_toolkit._atk.loop import runner
from agent_toolkit._common import (
    native_launch,
    plugin_environment,
    published_distribution,
)
from agent_toolkit._testing import distribution_files


class _Restarted(Exception):
    pass


def test_run_restarts_in_place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[str]]] = []

    class FakeLoop:
        supervisor = Mock()

        def __init__(self, directory: pathlib.Path, *, launched_code: bool) -> None:
            del launched_code
            self.directory = directory

        def run(self) -> tuple[int, pathlib.Path | None]:
            return 0, runner._ROOT

    def fake_execv(path: str, argv: list[str]) -> None:
        calls.append((path, list(argv)))
        raise _Restarted

    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(runner, "_Loop", FakeLoop)
    monkeypatch.setattr(published_distribution, "published_root", lambda running: None)
    monkeypatch.setattr(runner.os, "execv", fake_execv)
    monkeypatch.setattr(sys, "argv", ["atk.py", "wi", "process-loop", "run"])
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)

    with pytest.raises(_Restarted):
        runner.run()

    expected = published_distribution.restart_argv(runner._ROOT, ["wi", "process-loop", "run"])
    assert calls == [(expected[0], expected)]
    assert os.environ.pop(runner.RESTARTED_ENV) == "1"


def _loop(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> runner._Loop:
    loop = object.__new__(runner._Loop)
    loop.directory = tmp_path
    loop.supervisor = cast(Any, types.SimpleNamespace(supervisor_id="sup"))
    loop.waiter = cast(Any, types.SimpleNamespace(close=lambda: None))
    loop.stopping = False
    loop.stop_signal = None
    loop.launched_code = False
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    return loop


@pytest.fixture(name="dotfiles")
def _dotfiles(tmp_path: pathlib.Path) -> pathlib.Path:
    return distribution_files.dotfiles(tmp_path)


class _FakeSupervisor:
    def __init__(self, actions: list[Any]) -> None:
        self.supervisor_id = "supervisor-1"
        self.state = type(
            "State",
            (),
            {
                "pending_handoff": None,
                "orchestrator": None,
                "failure_pause_until": None,
                "service_scope": "normal",
            },
        )()
        self.waiting = False
        self.retries_at_check_interval = lambda: False
        self.distributions: list[str] = []
        self._actions = actions

    def add_note(self, _ident: str, _text: str) -> None:
        raise AssertionError("マージキューを使う設定がない")

    def step(self, now: float, distribution: str) -> str:
        del now
        self.distributions.append(distribution)
        action = self._actions.pop(0) if self._actions else None
        if action is not None:
            action()
        return "continue"


def _run_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, running: pathlib.Path, actions: list[Any], *, launched_code: bool
) -> tuple[pathlib.Path | None, list[str]]:
    supervisor = _FakeSupervisor(actions)

    class Waiter:
        process = None

        def __init__(self, path: pathlib.Path) -> None:
            del path

        def close(self) -> None:
            pass

    monkeypatch.setattr(runner, "_ROOT", running)
    monkeypatch.setattr(runner.sv, "Supervisor", lambda directory, ops, box: supervisor)
    monkeypatch.setattr(runner, "AgentsOperations", lambda directory: Mock(supervisor_id=""))
    monkeypatch.setattr(runner.sessions, "Waiter", Waiter)
    monkeypatch.setattr(runner.children, "_service_scope", None)
    monkeypatch.setattr(runner.leases, "reconcile", lambda session_id, now: None)
    monkeypatch.setattr(runner, "_TICK_SECONDS", 0.0)
    monkeypatch.setattr(runner, "_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(runner, "_GENERATION_SECONDS", 0.0)
    monkeypatch.setattr(runner.signal, "signal", lambda number, handler: None)
    directory = tmp_path / "supervisor"
    directory.mkdir()
    code, target = runner._Loop(directory, launched_code=launched_code).run()
    assert code == 0
    return target, supervisor.distributions


def test_worktree_changes_neither_restart_nor_change_the_distribution(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worktree_module = dotfiles / "agent-toolkit" / "agent_toolkit" / "module.py"
    actions = [
        lambda: worktree_module.write_text("# 取り込み1\n", encoding="utf-8"),
        lambda: (dotfiles / "agent-toolkit" / "scripts" / "launch.py").write_text("# 取り込み2\n", encoding="utf-8"),
        lambda: distribution_files.publish(dotfiles, "b"),
    ]

    target, distributions = _run_loop(
        monkeypatch, tmp_path, distribution_files.release(dotfiles, "a"), actions, launched_code=False
    )

    assert f"コード {distribution_files.release(dotfiles, 'a')}、" in capsys.readouterr().out
    assert target == distribution_files.release(dotfiles, "b")
    assert distributions == [published_distribution.generation(distribution_files.release(dotfiles, "a"))] * 3
    assert published_distribution.generation(distribution_files.release(dotfiles, "b")) != distributions[0]


@pytest.mark.parametrize("error", [KeyError("launch"), TypeError("row"), subprocess.TimeoutExpired("git", 1)])
def test_unexpected_record_does_not_end_the_loop(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    release, merge = Mock(side_effect=error), Mock(side_effect=error)
    monkeypatch.setattr(runner.scheduled_release, "advance", release)
    monkeypatch.setattr(runner.merge_queue_worker, "advance", merge)
    actions = [lambda: None, lambda: distribution_files.publish(dotfiles, "b")]
    target, _ = _run_loop(monkeypatch, tmp_path, distribution_files.release(dotfiles, "a"), actions, launched_code=False)
    assert target == distribution_files.release(dotfiles, "b") and release.called and merge.called


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動し直しの経路")
def test_a_new_published_distribution_restarts_through_its_launcher(dotfiles: pathlib.Path) -> None:
    target = runner.restart_target(distribution_files.release(dotfiles, "a"), "unused", launched_code=False)
    assert target is None
    distribution_files.publish(dotfiles, "b")

    target = runner.restart_target(distribution_files.release(dotfiles, "a"), "unused", launched_code=False)

    assert target == distribution_files.release(dotfiles, "b")
    argv = published_distribution.restart_argv(target, ["wi", "process-loop", "run"])
    assert argv[1:4] == [
        str(distribution_files.release(dotfiles, "b") / "scripts" / "launch.py"),
        "--prepare-if-missing",
        str(distribution_files.release(dotfiles, "b") / "agent_toolkit" / "atk.py"),
    ]


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windowsの起動し直しの経路")
@pytest.mark.parametrize("native", [False, True])
def test_a_new_published_distribution_restarts_through_its_windows_launcher(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    launcher = tmp_path / "atk-launcher.exe"
    for module in (plugin_environment, native_launch):
        monkeypatch.setattr(module, "native_launcher", lambda: launcher if native else None)
    distribution_files.publish(dotfiles, "b")

    target = runner.restart_target(distribution_files.release(dotfiles, "a"), "unused", launched_code=False)

    assert target == distribution_files.release(dotfiles, "b")
    argv = published_distribution.restart_argv(target, ["wi", "process-loop", "run"])
    root = distribution_files.release(dotfiles, "b")
    launch = (
        [str(launcher), str(root), "--prepare-if-missing", str(root / "agent_toolkit" / "atk.py")]
        if native
        else [argv[0], "/d", "/c", str(root / "scripts" / "atk.cmd")]
    )
    assert argv == [*launch, "wi", "process-loop", "run"]


def test_launched_code_restarts_only_when_its_own_generation_changes(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = (dotfiles / "agent-toolkit").resolve()
    actions = [
        lambda: distribution_files.publish(dotfiles, "b"),
        lambda: (worktree / "agent_toolkit" / "module.py").write_text("# 取り込み\n", encoding="utf-8"),
    ]

    target, distributions = _run_loop(monkeypatch, tmp_path, worktree, actions, launched_code=True)

    assert target == worktree
    assert len(distributions) == 2


def _start(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, running: pathlib.Path, *, launched_code: bool) -> list[str]:
    calls: list[str] = []

    class FakeLoop:
        supervisor = Mock()

        def __init__(self, directory: pathlib.Path, *, launched_code: bool) -> None:
            del directory, launched_code

        def run(self) -> tuple[int, pathlib.Path | None]:
            return 0, None

    def fake_execv(path: str, argv: list[str]) -> None:
        del path
        calls.extend(argv)
        raise _Restarted

    monkeypatch.setattr(runner, "_ROOT", running)
    monkeypatch.setattr(runner, "root", lambda: tmp_path / "supervisor")
    monkeypatch.setattr(runner, "_Loop", FakeLoop)
    monkeypatch.setattr(runner.os, "execv", fake_execv)
    argv = ["wi", "process-loop", "run", *(["--launched-code"] if launched_code else [])]
    monkeypatch.setattr(sys, "argv", ["atk.py", *argv])
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)
    with contextlib.suppress(_Restarted):
        assert runner.run(launched_code=launched_code) == 0
    assert runner.RESTARTED_ENV not in os.environ
    return calls


def test_starting_from_the_worktree_moves_to_the_published_distribution(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _start(monkeypatch, tmp_path, (dotfiles / "agent-toolkit").resolve(), launched_code=False)

    assert calls == published_distribution.restart_argv(
        distribution_files.release(dotfiles, "a"), ["wi", "process-loop", "run"]
    )


def test_starting_from_the_published_distribution_stays(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _start(monkeypatch, tmp_path, distribution_files.release(dotfiles, "a"), launched_code=False) == []


def test_starting_without_a_marketplace_stays_on_the_launched_code(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (dotfiles / published_distribution.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json").unlink()

    assert _start(monkeypatch, tmp_path, (dotfiles / "agent-toolkit").resolve(), launched_code=False) == []


def test_starting_with_launched_code_stays_on_the_worktree(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _start(monkeypatch, tmp_path, (dotfiles / "agent-toolkit").resolve(), launched_code=True) == []


@pytest.mark.parametrize("restarted", [False, True], ids=["started", "updated"])
def test_a_new_start_retries_the_launch_at_once_and_an_update_keeps_the_pause(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, restarted: bool
) -> None:
    until = time.time() + 1800
    state = {"supervisor_id": "supervisor-1", "failure_pause_until": until, "failure_pause_cause": "枠切れ"}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    stopped = tmp_path / "stopped.json"
    stopped.write_text(json.dumps({"at": 1, "detail": "起動できない", "resume_at": until}), encoding="utf-8")
    seen: list[tuple[float | None, bool]] = []

    class Supervisor(runner.sv.Supervisor):
        def step(self, now: float, distribution: str) -> Any:
            del now, distribution
            seen.append((self.state.failure_pause_until, stopped.exists()))
            return "stop"

    monkeypatch.setattr(runner.sv, "Supervisor", Supervisor)
    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(published_distribution, "published_root", lambda running: None)
    monkeypatch.setattr(runner.leases, "reconcile", lambda session_id, now: None)
    monkeypatch.setattr(runner, "_claim_publishers", lambda: None)
    monkeypatch.setattr(runner.signal, "signal", lambda number, handler: None)
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)
    if restarted:
        monkeypatch.setenv(runner.RESTARTED_ENV, "1")

    assert runner.run() == 0

    assert seen == ([(until, True)] if restarted else [(None, False)])


_REPLACED = """
import json, os, pathlib, subprocess, sys, time
import psutil
from agent_toolkit._atk.loop import runner

directory = pathlib.Path(sys.argv[1])
if len(sys.argv) == 2:
    waits = "import pathlib, sys, time\\nwhile not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.01)"
    for code in ("", waits):
        child = subprocess.Popen([sys.executable, "-c", code, str(directory / "release")])
        if not code:
            while psutil.Process(child.pid).status() != psutil.STATUS_ZOMBIE:
                time.sleep(0.01)
    os.environ[runner.RESTARTED_ENV] = "1"
    os.execv(sys.executable, [sys.executable, "-c", os.environ["SCRIPT"], str(directory), "replaced"])

seen = []

class Supervisor(runner.sv.Supervisor):
    def step(self, now, distribution):
        children = psutil.Process().children()
        seen.append(len(children))
        if len(seen) == 1:
            (directory / "release").touch()
            while any(child.status() != psutil.STATUS_ZOMBIE for child in children):
                time.sleep(0.01)
            return "continue"
        return "stop"

runner.sv.Supervisor = Supervisor
runner.root = lambda: directory
runner._TICK_SECONDS = runner._CHECK_SECONDS = 0.0
runner.leases.reconcile = lambda session_id, now: None
runner._claim_publishers = lambda: None
runner.scheduled_release.advance = runner.merge_queue_worker.advance = lambda *args, **kwargs: None
runner.published_distribution.published_root = lambda running: None
code = runner.run()
(directory / "seen.json").write_text(json.dumps([code, seen]), encoding="utf-8")
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIXのexecvだけが子を引き継ぐ")
def test_children_started_before_an_in_place_restart_are_reaped(tmp_path: pathlib.Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _REPLACED, str(tmp_path)],
        cwd=runner.children.PLUGIN_ROOT,
        env={**os.environ, "SCRIPT": _REPLACED},
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "seen.json").read_text(encoding="utf-8")) == [0, [1, 0]], result.stderr


def test_a_file_changed_while_reading_the_distribution_does_not_end_the_supervisor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers: list[Any] = [ValueError("読取中に配布物が変化した"), tmp_path / "next"]

    def target(running: pathlib.Path, current: str, *, launched_code: bool) -> pathlib.Path:
        del running, current, launched_code
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(runner, "restart_target", target)

    assert _run_loop(monkeypatch, tmp_path, runner._ROOT, [], launched_code=True)[0] == tmp_path / "next"
    assert "読取中に配布物が変化した" in capsys.readouterr().out
