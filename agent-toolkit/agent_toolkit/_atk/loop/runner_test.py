"""スーパーバイザーの起動し直しと、管理サービスの起動待ちの表示の振る舞い。  pyfltr: allow-comment

起動し直しはスーパーバイザーの上に残るプロセスの段数を増やさず、公開中の配布物が変わった時だけ起こる。
`os.execv`は偽物で置き換え、渡す引数を確かめる。
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import signal
import sys
import threading
import time
import types
from typing import Any, cast
from unittest.mock import Mock

import pytest

from agent_toolkit._atk.loop import runner
from agent_toolkit._common import (
    plugin_environment,
    service_distribution,
)


class _Restarted(Exception):
    """偽の`os.execv`が呼ばれたことを示す。  pyfltr: allow-comment"""


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動し直しの経路")
def test_restart_argv_bypasses_uv(tmp_path: pathlib.Path) -> None:
    argv = runner.restart_argv(tmp_path, ["wi", "process-loop", "run"])

    # uvを経由すると、置き換わったスーパーバイザーのPIDがuvになる。  # pyfltr: allow-comment
    # 新しいスーパーバイザーはその子になる。  # pyfltr: allow-comment
    assert argv[0] == str(plugin_environment.base_python())
    assert not any(pathlib.Path(part).name in ("uv", "atk", "atk-launcher") for part in argv)
    assert argv[1:] == [
        str(tmp_path / "scripts" / "launch.py"),
        "--prepare-if-missing",
        str(tmp_path / "agent_toolkit" / "atk.py"),
        "wi",
        "process-loop",
        "run",
    ]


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
    monkeypatch.setattr(runner, "published_root", lambda running: None)
    monkeypatch.setattr(runner.os, "execv", fake_execv)
    monkeypatch.setattr(sys, "argv", ["atk.py", "wi", "process-loop", "run"])
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)

    with pytest.raises(_Restarted):
        runner.run()

    expected = runner.restart_argv(runner._ROOT, ["wi", "process-loop", "run"])
    assert calls == [(expected[0], expected)]
    # 起動し直したスーパーバイザーは、前のプロセスがロックを手放すのを待ってから取る。  # pyfltr: allow-comment
    assert os.environ.pop(runner.RESTARTED_ENV) == "1"


@pytest.mark.skipif(not pathlib.Path("/proc/self/fd").is_dir(), reason="記述子の参照先を/procで読めるOSだけ")
def test_release_inherited_locks(tmp_path: pathlib.Path) -> None:
    with (tmp_path / "env.usage-lock").open("a+b") as lock, (tmp_path / "other").open("a+b") as other:
        os.set_inheritable(lock.fileno(), True)
        os.set_inheritable(other.fileno(), True)

        runner.release_inherited_locks()

        assert not os.get_inheritable(lock.fileno())
        assert os.get_inheritable(other.fileno())


def test_generation_ignores_tests_and_test_support_but_not_runtime_code(tmp_path: pathlib.Path) -> None:
    """試験補助だけの変更では世代を変えず、実行時に読むコードと手順の変更では変える。  pyfltr: allow-comment"""
    package = tmp_path / "agent_toolkit"
    (package / "_testing").mkdir(parents=True)
    (tmp_path / "skills" / "s").mkdir(parents=True)
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
    (package / "module.py").write_text("A = 1\n", encoding="utf-8")
    (package / "module_test.py").write_text("B = 1\n", encoding="utf-8")
    (package / "_testing" / "support.py").write_text("C = 1\n", encoding="utf-8")
    (tmp_path / "skills" / "s" / "SKILL.md").write_text("手順\n", encoding="utf-8")
    before = runner.generation(tmp_path)

    (package / "_testing" / "support.py").write_text("C = 2\n", encoding="utf-8")
    (package / "module_test.py").write_text("B = 2\n", encoding="utf-8")
    assert runner.generation(tmp_path) == before

    (package / "module.py").write_text("A = 2\n", encoding="utf-8")
    after_code = runner.generation(tmp_path)
    assert after_code != before
    (tmp_path / "skills" / "s" / "SKILL.md").write_text("手順2\n", encoding="utf-8")
    assert runner.generation(tmp_path) != after_code


@pytest.mark.parametrize(
    "changed",
    [
        "agent_toolkit/_agents_server/service.py",
        "agent_toolkit/_hooks/hook.py",
        "scripts/launch.py",
        "scripts/launch.py.lock",
        "hooks/hooks.json",
        "hooks/runtime_restart.ts",
        "mcp.json",
        "agent_toolkit/_atk/serve/static/app.js",
        "skills/s/scripts/tool.py",
        ".claude-plugin/plugin.json",
    ],
)
def test_generation_ignores_version_only_but_changes_with_any_runtime_content(tmp_path: pathlib.Path, changed: str) -> None:
    """版だけが違う配布物では交代させず、後任へ届けるべき実行時の内容が変われば必ず交代させる。  pyfltr: allow-comment"""
    manifest = tmp_path / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    for relative in (
        "agent_toolkit/atk.py",
        "agent_toolkit/_agents_server/service.py",
        "agent_toolkit/_hooks/hook.py",
        "hooks/hooks.json",
        "hooks/runtime_restart.ts",
        "mcp.json",
        "agent_toolkit/_atk/serve/static/app.js",
        "skills/s/scripts/tool.py",
    ):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "launch.py").write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "scripts" / "launch.py.lock").write_text("lock-1\n", encoding="utf-8")
    manifest.write_text('{"version": "1.0.0"}', encoding="utf-8")
    before = runner.generation(tmp_path)

    manifest.write_text('{"version": "1.0.1"}', encoding="utf-8")
    assert runner.generation(tmp_path) == before

    if changed.endswith("plugin.json"):
        manifest.write_text('{"version": "1.0.1", "mcpServers": {}}', encoding="utf-8")
    else:
        (tmp_path / changed).write_text("A = 2\n", encoding="utf-8")
    assert runner.generation(tmp_path) != before


def test_generation_ignores_tests_and_test_helpers(tmp_path: pathlib.Path) -> None:
    """試験・試験補助・キャッシュだけの変更では交代させない。  pyfltr: allow-comment"""
    (tmp_path / "agent_toolkit" / "_testing").mkdir(parents=True)
    (tmp_path / "agent_toolkit" / "atk.py").write_text("A = 1\n", encoding="utf-8")
    before = runner.generation(tmp_path)
    for relative in ("agent_toolkit/atk_test.py", "agent_toolkit/_testing/helper.py", "conftest.py", "hooks/hook.test.ts"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("A = 2\n", encoding="utf-8")
    assert runner.generation(tmp_path) == before


def _loop(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> runner._Loop:
    loop = object.__new__(runner._Loop)
    loop.directory = tmp_path
    loop.supervisor = cast(Any, types.SimpleNamespace(supervisor_id="sup"))
    loop.waiter = cast(Any, types.SimpleNamespace(close=lambda: None))
    loop.host_waiter = cast(Any, types.SimpleNamespace(close=lambda: None))
    loop.stopping = False
    loop.stop_signal = None
    loop.launched_code = False
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    return loop


def test_long_service_wait_is_announced_until_it_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = _loop(tmp_path, monkeypatch)
    monkeypatch.setattr(runner, "_WAIT_NOTICE_SECONDS", 0.01)
    reminded = threading.Event()
    original_print = print

    def ensure_service(_supervisor_id: str) -> None:
        assert reminded.wait()

    def recording_print(*args: object, **kwargs: Any) -> None:
        if args and str(args[0]).startswith("管理サービスの起動を待っている（"):
            reminded.set()
        original_print(*args, **kwargs)

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)
    monkeypatch.setattr("builtins.print", recording_print)
    monkeypatch.setattr(runner, "generation", lambda _root: loop._signal(signal.SIGTERM, None) or "g1")

    assert loop.run() == (0, None)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "管理サービスの起動を確かめている"
    assert any(line.startswith("管理サービスの起動を待っている（") for line in lines[1:])
    assert lines[-2].startswith("スーパーバイザーを起動した（g1、")
    assert lines[-1] == "SIGTERMを受けたためスーパーバイザーを止める"


def test_ctrl_c_during_service_wait_reports_the_wait_and_returns_130(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    register = signal.signal
    prior_int = signal.getsignal(signal.SIGINT)
    prior_term = signal.getsignal(signal.SIGTERM)
    assert prior_int is not None and prior_term is not None
    loop = _loop(tmp_path, monkeypatch)
    monkeypatch.setattr(runner.signal, "signal", register)

    def ensure_service(_supervisor_id: str) -> None:
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)

    try:
        register(signal.SIGINT, signal.default_int_handler)
        assert loop.run() == (130, None)
    finally:
        register(signal.SIGINT, prior_int)
        register(signal.SIGTERM, prior_term)
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1].startswith("管理サービスの起動待ちを中断した（") and lines[-1].endswith("秒経過）")


def _distribution(directory: pathlib.Path, version: str) -> pathlib.Path:
    """起動し直しに使うファイルを持つagent-toolkitの配布物を作る。  pyfltr: allow-comment"""
    (directory / ".claude-plugin").mkdir(parents=True)
    (directory / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    for name in ("scripts/launch.py", "scripts/atk.cmd", "agent_toolkit/atk.py", "agent_toolkit/module.py"):
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(f"# {version}\n", encoding="utf-8")
    return directory.resolve()


def _publish(dotfiles: pathlib.Path, release: str) -> None:
    """update-dotfilesと同じ形で、ローカル導入用marketplaceのsourceを配布物へ向ける。  pyfltr: allow-comment"""
    catalog = dotfiles / runner.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    plugins = [
        {"name": "agent-basics", "source": f"./releases/{release}/agent-basics"},
        {"name": "agent-toolkit", "source": f"./releases/{release}/agent-toolkit"},
    ]
    catalog.write_text(json.dumps({"name": "ak110-dotfiles", "plugins": plugins}), encoding="utf-8")


@pytest.fixture(name="dotfiles")
def _dotfiles(tmp_path: pathlib.Path) -> pathlib.Path:
    """作業ツリーと、そこから公開した配布物2つ（aとb）を持つdotfiles。公開中はa。  pyfltr: allow-comment"""
    dotfiles = tmp_path / "dotfiles"
    _distribution(dotfiles / "agent-toolkit", "1.0.0")
    for release in ("a", "b"):
        _distribution(dotfiles / runner.LOCAL_MARKETPLACE / "releases" / release / "agent-toolkit", f"1.0.0.{release}")
    _publish(dotfiles, "a")
    return dotfiles


def _release(dotfiles: pathlib.Path, release: str) -> pathlib.Path:
    return (dotfiles / runner.LOCAL_MARKETPLACE / "releases" / release / "agent-toolkit").resolve()


def test_published_root_is_read_from_the_same_marketplace(dotfiles: pathlib.Path) -> None:
    """作業ツリーと配布物のどちらで動いていても、同じmarketplace.jsonのsourceを返す。  pyfltr: allow-comment"""
    assert runner.published_root((dotfiles / "agent-toolkit").resolve()) == _release(dotfiles, "a")
    assert runner.published_root(_release(dotfiles, "a")) == _release(dotfiles, "a")
    assert runner.published_root(_release(dotfiles, "b")) == _release(dotfiles, "a")


@pytest.mark.parametrize(
    "catalog",
    [
        None,
        "{",
        json.dumps({"plugins": [{"name": "agent-basics", "source": "./releases/a/agent-basics"}]}),
        json.dumps({"plugins": [{"name": "agent-toolkit", "source": "./releases/missing/agent-toolkit"}]}),
    ],
    ids=["no-marketplace", "unreadable", "no-agent-toolkit", "missing-target"],
)
def test_published_root_is_none_when_it_cannot_be_resolved(dotfiles: pathlib.Path, catalog: str | None) -> None:
    path = dotfiles / runner.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json"
    if catalog is None:
        path.unlink()
    else:
        path.write_text(catalog, encoding="utf-8")

    assert runner.published_root((dotfiles / "agent-toolkit").resolve()) is None


class _FakeSupervisor:
    """`step`へ渡された配布物の値を記録し、点検の回数に応じて手元のファイルを変える。  pyfltr: allow-comment"""

    def __init__(self, actions: list[Any]) -> None:
        self.supervisor_id = "supervisor-1"
        self.state = type(
            "State",
            (),
            {
                "pending_handoff": None,
                "orchestrator": None,
                "failure_pause_until": None,
                "launch_wait_until": None,
                "service_scope": "normal",
            },
        )()
        self.retries_at_check_interval = lambda: False
        self.distributions: list[str] = []
        self._actions = actions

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
    """実行中のrootをrunningにして`_Loop.run`を回し、起動し直し先と`step`へ渡した値を返す。  pyfltr: allow-comment"""
    supervisor = _FakeSupervisor(actions)

    class Waiter:
        process = None

        def __init__(self, path: pathlib.Path, *, status_host: str | None = None, retry_absent: bool = True) -> None:
            del path, status_host, retry_absent

        def close(self) -> None:
            pass

    monkeypatch.setattr(runner, "_ROOT", running)
    monkeypatch.setattr(runner.sv, "Supervisor", lambda directory, ops, state_dir, box: supervisor)
    monkeypatch.setattr(runner, "AgentsOperations", lambda directory: type("Ops", (), {"supervisor_id": ""})())
    monkeypatch.setattr(runner.sessions, "Waiter", Waiter)
    monkeypatch.setattr(runner.children, "ensure_service", lambda session_id: None)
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
    """公開中の配布物で動くと、作業ツリーへの統合では起動し直さず、`step`へ渡す値も変えない。  pyfltr: allow-comment

    sourceが別の配布物へ変わった時に、その配布物で起動し直す。
    """
    worktree_module = dotfiles / "agent-toolkit" / "agent_toolkit" / "module.py"
    actions = [
        lambda: worktree_module.write_text("# 統合1\n", encoding="utf-8"),
        lambda: (dotfiles / "agent-toolkit" / "scripts" / "launch.py").write_text("# 統合2\n", encoding="utf-8"),
        lambda: _publish(dotfiles, "b"),
    ]

    target, distributions = _run_loop(monkeypatch, tmp_path, _release(dotfiles, "a"), actions, launched_code=False)

    # 起動時の行に実行中のコードの所在を出し、どの配布物で動いているかを確かめられるようにする。  # pyfltr: allow-comment
    assert f"コード {_release(dotfiles, 'a')}、" in capsys.readouterr().out
    assert target == _release(dotfiles, "b")
    assert distributions == [runner.generation(_release(dotfiles, "a"))] * 3
    assert runner.generation(_release(dotfiles, "b")) != distributions[0]


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動し直しの経路")
def test_a_new_published_distribution_restarts_through_its_launcher(dotfiles: pathlib.Path) -> None:
    target = runner.restart_target(_release(dotfiles, "a"), "unused", launched_code=False)
    assert target is None
    _publish(dotfiles, "b")

    target = runner.restart_target(_release(dotfiles, "a"), "unused", launched_code=False)

    assert target == _release(dotfiles, "b")
    argv = runner.restart_argv(target, ["wi", "process-loop", "run"])
    assert argv[1:4] == [
        str(_release(dotfiles, "b") / "scripts" / "launch.py"),
        "--prepare-if-missing",
        str(_release(dotfiles, "b") / "agent_toolkit" / "atk.py"),
    ]


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windowsの起動し直しの経路")
def test_a_new_published_distribution_restarts_through_its_cmd_launcher(dotfiles: pathlib.Path) -> None:
    _publish(dotfiles, "b")

    target = runner.restart_target(_release(dotfiles, "a"), "unused", launched_code=False)

    assert target == _release(dotfiles, "b")
    argv = runner.restart_argv(target, ["wi", "process-loop", "run"])
    assert argv[1:] == ["/d", "/c", str(_release(dotfiles, "b") / "scripts" / "atk.cmd"), "wi", "process-loop", "run"]


def test_launched_code_restarts_only_when_its_own_generation_changes(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--launched-code`では公開中の配布物へ移らず、起動したコードの世代の変化で同じrootへ起動し直す。  pyfltr: allow-comment"""
    worktree = (dotfiles / "agent-toolkit").resolve()
    actions = [
        lambda: _publish(dotfiles, "b"),
        lambda: (worktree / "agent_toolkit" / "module.py").write_text("# 統合\n", encoding="utf-8"),
    ]

    target, distributions = _run_loop(monkeypatch, tmp_path, worktree, actions, launched_code=True)

    assert target == worktree
    assert len(distributions) == 2


def _start(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, running: pathlib.Path, *, launched_code: bool) -> list[str]:
    """`run`を起動し、起動直後のexecvの引数（移らなければ空）を返す。ループには入らない。  pyfltr: allow-comment"""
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

    assert calls == runner.restart_argv(_release(dotfiles, "a"), ["wi", "process-loop", "run"])


def test_starting_from_the_published_distribution_stays(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _start(monkeypatch, tmp_path, _release(dotfiles, "a"), launched_code=False) == []


def test_starting_without_a_marketplace_stays_on_the_launched_code(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (dotfiles / runner.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json").unlink()

    assert _start(monkeypatch, tmp_path, (dotfiles / "agent-toolkit").resolve(), launched_code=False) == []


def test_starting_with_launched_code_stays_on_the_worktree(
    dotfiles: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _start(monkeypatch, tmp_path, (dotfiles / "agent-toolkit").resolve(), launched_code=True) == []


@pytest.mark.parametrize("stop_early", [False, True])
def test_supervisor_stays_running_or_stops_on_request_while_foreign_acceptance_is_held(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stop_early: bool
) -> None:
    fake = _FakeSupervisor([])
    directory = tmp_path / "loop"
    directory.mkdir()
    monkeypatch.setattr(runner.sv, "Supervisor", lambda *args, **kwargs: fake)
    monkeypatch.setattr(runner.children, "pin_service_scope", lambda _scope: None)
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(runner, "_CHECK_SECONDS", 4)
    now = 0.0
    checks = []

    def ensure(_session_id: str) -> None:
        checks.append(now)
        if now < 8:
            raise service_distribution.AcceptanceOutsideNamespace("生存する別受付")
        (directory / "stop.json").write_text("{}", encoding="utf-8")

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds
        if stop_early:
            (directory / "stop.json").write_text("{}", encoding="utf-8")

    def step(*_args: object) -> str:
        return "stop"

    monkeypatch.setattr(fake, "step", step)
    monkeypatch.setattr(runner.leases, "reconcile", lambda *_args: None)
    monkeypatch.setattr(runner.children, "ensure_service", ensure)
    monkeypatch.setattr(runner.time, "monotonic", lambda: now)
    monkeypatch.setattr(runner.time, "sleep", sleep)
    assert runner._Loop(directory, launched_code=True).run() == (0, None)
    assert checks == ([0] if stop_early else [0, 4, 8])
    assert capsys.readouterr().out.count("受付を利用できないため、起動できるまで待つ") == 1


@pytest.mark.parametrize("restarted", [False, True], ids=["started", "updated"])
def test_a_new_start_retries_the_launch_at_once_and_an_update_keeps_the_pause(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, restarted: bool
) -> None:
    """失敗による休止は起動し直せば終わり、配布物の更新では理由とともに残る。  pyfltr: allow-comment"""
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
    monkeypatch.setattr(runner, "published_root", lambda running: None)
    monkeypatch.setattr(runner.children, "current_scope", lambda session_id: "normal")
    monkeypatch.setattr(runner.children, "ensure_service", lambda session_id: None)
    monkeypatch.setattr(runner.children, "_service_scope", None)
    monkeypatch.setattr(runner.leases, "reconcile", lambda session_id, now: None)
    monkeypatch.setattr(runner, "_claim_publishers", lambda: None)
    monkeypatch.setattr(runner.signal, "signal", lambda number, handler: None)
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)
    if restarted:
        monkeypatch.setenv(runner.RESTARTED_ENV, "1")

    assert runner.run() == 0

    assert seen == ([(until, True)] if restarted else [(None, False)])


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
