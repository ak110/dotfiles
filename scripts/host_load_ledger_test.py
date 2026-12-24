import json
import pathlib
import subprocess
import sys

import host_load_ledger
import pytest

_SERVER = "python /x/agent_toolkit/_agents_server/service.py agents-server"


@pytest.mark.parametrize(
    ("commands", "source"),
    [
        (["python /x/agent_toolkit/atk.py serve"], "atk serve"),
        (["git status", "python /x/agent_toolkit/hook.py pretooluse", "/usr/bin/claude -p", _SERVER], "フック"),
        (["python /x/agent_toolkit/atk.py wi list", "python -m pytest -n4", "bash -lc", "codex app-server"], "試験(pytest)"),
        (["git log", "bash -lc x", "/x/codex app-server", _SERVER], "Codexが動かしたコマンド"),
        (["/x/codex app-server", _SERVER], "Codex"),
        ([_SERVER, "systemd --user"], "agents_server"),
        ([_SERVER, "update-dotfiles", "python /x/agent_toolkit/atk.py wi process-loop run"], "agents_server"),
        (["sshd", "systemd"], "そのほか"),
    ],
)
def test_source_is_the_tool_that_started_the_command(commands: list[str], source: str) -> None:
    assert host_load_ledger.source_of(commands) == source


@pytest.mark.real_host
@pytest.mark.skipif(sys.platform != "linux", reason="Linuxの/procだけを読む")
def test_cpu_of_living_and_vanished_children_is_fully_counted(tmp_path: pathlib.Path) -> None:
    burn = "import time\nwhile time.process_time() < {}: pass"
    script = f"""
import resource, subprocess, sys
for _ in range(8):
    subprocess.run([sys.executable, "-S", "-c", {burn.format(0.05)!r}], check=True)
{burn.format(0.6)}
used = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
print(sum(item.ru_utime + item.ru_stime for item in used), flush=True)
sys.stdin.read()
"""
    marker = "agent_toolkit/atk.py serve"
    program = tmp_path / "burn.py"
    program.write_text(script, encoding="utf-8")
    with subprocess.Popen(
        [sys.executable, str(program), marker], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as child:
        ledger = host_load_ledger.Ledger()
        assert child.stdout is not None and child.stdin is not None
        used = float(child.stdout.readline())
        ledger.sample()
        keys = [key for key in ledger.own if any(marker in command for command in ledger.chain(key))]
        counted = sum(ledger.own[key] + ledger.unseen[key] for key in keys) / host_load_ledger._TICKS
        child.stdin.close()
    assert counted == pytest.approx(used, abs=0.25)


@pytest.mark.parametrize("parent_first", [True, False])
def test_child_reaped_during_a_scan_is_not_counted_as_unseen(monkeypatch: pytest.MonkeyPatch, *, parent_first: bool) -> None:
    def process(parent: int, children: int = 0) -> host_load_ledger._Process:
        return host_load_ledger._Process(1, parent, 3000 if parent else 0, children)

    alive = {1: process(0), 2: process(1)}
    torn = {1: process(0)} if parent_first else {1: process(0, 3000), 2: process(1)}
    reaped = {1: process(0, 3000)}
    short_child = {1: process(0, 3007)}
    scans = iter([alive, torn, reaped, short_child, short_child])
    monkeypatch.setattr(host_load_ledger.Ledger, "_scan", lambda _self: next(scans))
    ledger = host_load_ledger.Ledger()
    for _ in range(4):
        ledger.sample()
    assert ledger.unseen[1, 1] == 7


def test_processes_waiting_for_the_disk_are_counted_per_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    waiting = {1: host_load_ledger._Process(1, 0, 0, 0, blocked=True)}
    scans = iter([waiting, waiting, {1: host_load_ledger._Process(1, 0, 0, 0)}])
    monkeypatch.setattr(host_load_ledger.Ledger, "_scan", lambda _self: next(scans))
    ledger = host_load_ledger.Ledger()
    ledger.sample()
    ledger.sample()
    assert ledger.blocked[1, 1] / ledger.samples == 0.5


def test_orphan_reaped_by_systemd_is_not_counted_as_unseen(monkeypatch: pytest.MonkeyPatch) -> None:
    init = host_load_ledger._Process(1, 0, 0, 0)
    alive = {1: init, 2: host_load_ledger._Process(1, 1, 5, 0), 3: host_load_ledger._Process(1, 2, 3000, 0)}
    scans = iter([alive, {1: host_load_ledger._Process(1, 0, 0, 3005)}, {1: host_load_ledger._Process(1, 0, 0, 6005)}])
    monkeypatch.setattr(host_load_ledger.Ledger, "_scan", lambda _self: next(scans))
    ledger = host_load_ledger.Ledger()
    ledger._commands[1, 1] = "/usr/lib/systemd/systemd --user", 0.0
    ledger.sample()
    ledger.sample()
    assert not ledger.unseen[1, 1]


@pytest.mark.real_host
@pytest.mark.skipif(sys.platform != "linux", reason="Linuxの/procだけを読む")
def test_second_run_shows_the_change_from_the_saved_run(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    saved = tmp_path / "before.json"
    assert host_load_ledger.main(["--seconds", "0.1", "--windows", "1", "--save", str(saved)]) == 0
    before = json.loads(saved.read_text(encoding="utf-8"))
    before["sources"]["消えた出どころ"] = {"cores": 1.5, "unseen": 0.0, "wait": 0.0, "switches": 0.0, "commands": {}}
    saved.write_text(json.dumps(before), encoding="utf-8")
    capsys.readouterr()
    assert host_load_ledger.main(["--seconds", "0.1", "--windows", "1", "--baseline", str(saved)]) == 0
    assert "1.50→0.00" in capsys.readouterr().out
