import json
import pathlib
import types

import pytest

from pytools._internal import codex_daemon_clients, codex_daemon_turns, codex_processes

_LISTEN_PATH = "/tmp/ユーザー名/codex-daemon-1000/control"


class _Process:
    def __init__(self, pid: int, arguments: list[str], parents: tuple[int, ...] = ()) -> None:
        self.pid = pid
        self.arguments = arguments
        self.parent_pids = parents

    def cmdline(self) -> list[str]:
        return self.arguments

    def name(self) -> str:
        return pathlib.PurePath(self.arguments[0]).name

    def parents(self) -> list[types.SimpleNamespace]:
        return [types.SimpleNamespace(pid=pid) for pid in self.parent_pids]


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    *,
    platform: str,
    sessions: dict[int, list[str]],
    connections: tuple[tuple[str, int | None], ...] = (),
    executor_parents: tuple[int, ...] = (),
    daemon_arguments: tuple[str, ...] = (),
) -> None:
    daemon = _Process(100, ["codex", "app-server", "--listen", "unix://", "--managed-daemon", *daemon_arguments])
    processes = {100: daemon, **{pid: _Process(pid, arguments) for pid, arguments in sessions.items()}}
    current = _Process(999, ["python"], executor_parents)
    monkeypatch.setattr(codex_daemon_clients.sys, "platform", platform)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(
        codex_processes,
        "codex_processes",
        lambda: (
            codex_processes.CodexProcess(100, "codex app-server --managed-daemon", "managed-daemon"),
            *(
                codex_processes.CodexProcess(pid, pathlib.PurePath(arguments[0]).name.removesuffix(".exe"), "session")
                for pid, arguments in sessions.items()
            ),
        ),
    )
    monkeypatch.setattr(codex_daemon_clients.psutil, "Process", lambda pid=None: current if pid is None else processes[pid])
    rows = ["Num RefCount Protocol Flags Type St Inode Path", f"0: 2 0 10000 1 01 500 {_LISTEN_PATH}"]
    peers = {}
    for index, (state, peer) in enumerate(connections):
        inode = str(600 + index)
        rows.append(f"0: 3 0 0 1 {state} {inode} {_LISTEN_PATH}")
        if peer is not None:
            peers[inode] = peer
    rows.append("0: 3 0 0 1 03 700")
    proc_net_unix = tmp_path / "unix"
    proc_net_unix.write_text("\n".join(rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(codex_daemon_clients, "_PROC_NET_UNIX", proc_net_unix)
    inodes = {"500", "700", *(str(600 + index) for index in range(len(connections)))}
    monkeypatch.setattr(codex_daemon_clients, "_socket_inodes", lambda pid: inodes if pid == 100 else set())
    monkeypatch.setattr(codex_daemon_clients, "_unix_peers", lambda: peers)
    monkeypatch.setattr(codex_daemon_turns, "unsettled_threads", lambda: ())


def test_linux_counts_only_connections_to_listening_socket(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _setup(monkeypatch, tmp_path, platform="linux", sessions={}, connections=(("02", None),))
    judgement = codex_daemon_clients.judge()
    assert judgement.verdict == "no-clients"
    assert judgement.clients == ()


def test_linux_reports_connected_peer(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _setup(monkeypatch, tmp_path, platform="linux", sessions={300: ["codex"]}, connections=(("03", 300),))
    judgement = codex_daemon_clients.judge()
    assert judgement.verdict == "clients"
    assert [(client.pid, client.executor) for client in judgement.clients] == [(300, False)]
    assert any("接続: pid 300" in line for line in codex_daemon_clients.describe(judgement))


@pytest.mark.parametrize(("connections", "verdict"), [(1, "executor-only"), (2, "clients")])
def test_executor_connection_is_separated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, connections: int, verdict: str
) -> None:
    _setup(
        monkeypatch,
        tmp_path,
        platform="linux",
        sessions={},
        connections=(("03", None),) * connections,
        executor_parents=(50, 100, 1),
    )
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    judgement = codex_daemon_clients.judge()
    assert judgement.verdict == verdict
    assert [client.executor for client in judgement.clients] == [True] + [False] * (connections - 1)
    lines = codex_daemon_clients.describe(judgement)
    assert any(line.startswith("接続（実行元）:") and "thread thread-1" in line for line in lines)


@pytest.mark.parametrize(
    ("arguments", "counted"),
    [
        (["codex"], True),
        (["CODEX.exe"], True),
        (["codex", "resume", "--last"], True),
        (["codex", "app-server", "proxy"], True),
        (["codex", "--remote", "unix://"], True),
        (["codex", "exec", "--remote=unix://", "task"], True),
        (["node", "C:/npm/node_modules/@openai/codex/bin/codex.js", "--model", "x"], True),
        (["codex", "exec", "task"], False),
        (["codex", "-C", "work", "exec", "task"], False),
        (["codex", "--model", "delete", "resume"], True),
        (["codex", "--cd", "exec", "app-server", "proxy"], True),
        (["codex", "app-server", "--log-dir", "proxy", "--stdio"], False),
        (["codex", "--", "--no-daemon", "--remote", "ws://host"], True),
        (["codex", "-C", "--", "exec"], True),
        (["codex", "agents"], True),
        (["codex", "queue", "--resume"], True),
        (["codex", "unknown"], True),
        (["codex", "--cd=work", "delete", "id"], False),
        (["codex", "-c", "model=x", "plugin", "list"], False),
        (["codex", "doctor"], False),
        (["codex", "features", "list"], False),
        (["codex-windows-sandbox-service.exe"], False),
        (["codex-medium"], False),
        (["codex", "app-server", "--stdio"], False),
        (["codex", "--no-daemon"], False),
        (["codex", "--remote", "ws://127.0.0.1:4000", "--cd", "/w"], False),
        (["codex", "--remote=wss://host:1"], False),
        (["node", "C:/npm/node_modules/@openai/codex/bin/codex.js", "exec", "x"], False),
    ],
)
def test_windows_counts_launch_forms_that_may_connect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, arguments: list[str], counted: bool
) -> None:
    _setup(monkeypatch, tmp_path, platform="win32", sessions={300: arguments})
    judgement = codex_daemon_clients.judge()
    assert judgement.verdict == ("clients" if counted else "no-clients")


@pytest.mark.parametrize("source", ["argument", "settings", "broken-settings"])
def test_remote_control_is_undetermined(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, source: str) -> None:
    _setup(
        monkeypatch,
        tmp_path,
        platform="linux",
        sessions={},
        daemon_arguments=("--remote-control",) if source == "argument" else (),
    )
    settings = tmp_path / "codex" / "app-server-daemon" / "settings.json"
    if source != "argument":
        settings.parent.mkdir(parents=True)
        settings.write_text(
            "{" if source == "broken-settings" else json.dumps({"remote_control_enabled": True}), encoding="utf-8"
        )
    judgement = codex_daemon_clients.judge()
    assert judgement.verdict == "undetermined"
    assert ("設定を読めない" if source == "broken-settings" else "リモート操作") in judgement.reason


def test_disabled_remote_control_setting_is_counted(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _setup(monkeypatch, tmp_path, platform="linux", sessions={})
    settings = tmp_path / "codex" / "app-server-daemon" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"remote_control_enabled": False, "auto_update": True}), encoding="utf-8")
    assert codex_daemon_clients.judge().verdict == "no-clients"


def test_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    judgement = codex_daemon_clients.judge()
    assert judgement.verdict == "not-running"
    assert "稼働していない" in codex_daemon_clients.describe(judgement)[-1]


def test_running_turn_without_connection_is_not_restartable(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _setup(monkeypatch, tmp_path, platform="linux", sessions={})
    monkeypatch.setattr(codex_daemon_turns, "unsettled_threads", lambda: ("thread-1（active）",))
    judgement = codex_daemon_clients.judge()
    assert judgement.verdict == "working"
    assert any("thread-1" in line for line in codex_daemon_clients.describe(judgement))


def test_unanswered_turn_query_is_undetermined(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    def fail() -> tuple[str, ...]:
        raise codex_daemon_turns.QueryError("応答なし")

    _setup(monkeypatch, tmp_path, platform="linux", sessions={})
    monkeypatch.setattr(codex_daemon_turns, "unsettled_threads", fail)
    judgement = codex_daemon_clients.judge()
    assert judgement.verdict == "undetermined"
    assert "応答なし" in judgement.reason
