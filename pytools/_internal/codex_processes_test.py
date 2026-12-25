import os
import pathlib
import subprocess
import sys
import time
import typing
from types import SimpleNamespace

import psutil
import pytest
from agent_toolkit._testing import isolation

from pytools._internal import codex_processes


@pytest.fixture(autouse=True)
def _posix_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_processes, "os", SimpleNamespace(name="posix", getuid=lambda: 1000))


def _labels() -> tuple[str, ...]:
    return tuple(process.label for process in codex_processes.codex_processes())


def _patch_enumeration(monkeypatch: pytest.MonkeyPatch, processes: list[typing.Any], own: object = None) -> None:
    current: list[typing.Any] = []

    def listed(*_args: object, **_kwargs: object) -> typing.Iterator[typing.Any]:
        for process in processes:
            current[:] = [process]
            yield process

    def build(pid: int | None = None, **_kwargs: object) -> object:
        if pid is None:
            return own
        process = current[0]
        assert process.pid == pid
        return SimpleNamespace(pid=pid, as_dict=lambda _attributes, ad_value=None: process.info)

    monkeypatch.setattr(codex_processes.psutil, "process_iter", listed)
    monkeypatch.setattr(codex_processes.psutil, "Process", build)


def test_daemon_detection_excludes_other_users_and_prompt_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    uid = 1000
    monkeypatch.setattr(codex_processes.os, "getuid", lambda: uid, raising=False)
    processes = [
        SimpleNamespace(
            pid=1,
            info={"name": "codex", "exe": "/bin/codex", "cmdline": ["codex", "app-server"], "uids": SimpleNamespace(real=uid)},
        ),
        SimpleNamespace(
            pid=2,
            info={
                "name": "codex",
                "exe": "/bin/codex",
                "cmdline": ["codex", "app-server"],
                "uids": SimpleNamespace(real=uid + 1),
            },
        ),
        SimpleNamespace(
            pid=3,
            info={"name": "grep", "exe": "/bin/grep", "cmdline": ["grep", "@openai/codex"], "uids": SimpleNamespace(real=uid)},
        ),
    ]
    _patch_enumeration(monkeypatch, processes)
    labels = _labels()
    assert labels == ("codex app-server",)
    assert codex_processes.format_running_processes(labels) == "codex app-server (1件)"


def test_daemon_detection_excludes_zombie_of_same_user(monkeypatch: pytest.MonkeyPatch) -> None:
    uid = 1000
    monkeypatch.setattr(codex_processes.os, "getuid", lambda: uid, raising=False)
    owner = SimpleNamespace(real=uid)

    zombies = [
        SimpleNamespace(pid=pid, info={"name": "codex", "exe": "", "cmdline": [], "uids": owner, "status": status})
        for pid, status in ((1, codex_processes.psutil.STATUS_ZOMBIE), (2, codex_processes.psutil.STATUS_DEAD))
    ]
    running = SimpleNamespace(
        pid=3,
        info={
            "name": "codex",
            "exe": "/bin/codex",
            "cmdline": ["codex", "app-server"],
            "uids": owner,
            "status": codex_processes.psutil.STATUS_SLEEPING,
        },
    )
    processes = list(zombies)
    _patch_enumeration(monkeypatch, processes)
    assert not _labels()
    processes.append(running)
    assert _labels() == ("codex app-server",)


_DAEMON_EXE = "/home/user/.codex/packages/app-server-daemon/current/bin/codex"


def _process(pid: int, cmdline: list[str], *, ppid: int = 1, name: str = "codex", exe: str = _DAEMON_EXE) -> SimpleNamespace:
    return SimpleNamespace(
        pid=pid,
        info={
            "name": name,
            "exe": exe,
            "cmdline": cmdline,
            "uids": SimpleNamespace(real=1000),
            "status": "sleeping",
            "ppid": ppid,
        },
    )


def _patch_processes(monkeypatch: pytest.MonkeyPatch, processes: list[SimpleNamespace]) -> None:
    monkeypatch.setattr(codex_processes.os, "getuid", lambda: 1000, raising=False)
    _patch_enumeration(monkeypatch, processes)


def test_managed_daemon_and_update_loop_are_classified_by_launch_form(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_processes(
        monkeypatch,
        [
            _process(10, [_DAEMON_EXE, "app-server", "daemon", "pid-update-loop"]),
            _process(11, [_DAEMON_EXE, "app-server", "--listen", "unix://", "--managed-daemon"], ppid=10),
            _process(
                12,
                [_DAEMON_EXE.replace("/codex", "/codex-code-mode-host")],
                ppid=11,
                name="codex-code-mode-host",
                exe=_DAEMON_EXE.replace("/codex", "/codex-code-mode-host"),
            ),
        ],
    )
    assert [(process.pid, process.role) for process in codex_processes.codex_processes()] == [
        (10, "update-loop"),
        (11, "managed-daemon"),
        (12, "managed-daemon"),
    ]
    assert [process.executable for process in codex_processes.codex_processes()] == [
        _DAEMON_EXE,
        _DAEMON_EXE,
        _DAEMON_EXE.replace("/codex", "/codex-code-mode-host"),
    ]
    assert _labels()[1:] == ("codex app-server --managed-daemon", "codex-code-mode-host")


@pytest.mark.parametrize(
    "cmdline",
    [
        pytest.param(["codex", "app-server", "--stdio"], id="agents-server-stdio"),
        pytest.param(["codex"], id="interactive"),
        pytest.param(["codex", "exec", "app-server daemon pid-update-loop"], id="prompt-mentions-update-loop"),
        pytest.param(["codex", "--managed-daemon"], id="flag-without-app-server"),
    ],
)
def test_use_sessions_are_not_mistaken_for_daemon_processes(monkeypatch: pytest.MonkeyPatch, cmdline: list[str]) -> None:
    _patch_processes(monkeypatch, [_process(20, cmdline, exe="/bin/codex")])
    assert [process.role for process in codex_processes.codex_processes()] == ["session"]


_DENIED = object()


@pytest.mark.parametrize(
    ("info", "labels"),
    [
        pytest.param({"exe": None, "cmdline": []}, ("codex",), id="launcher"),
        pytest.param({"cmdline": ["codex", "診断ログの状態を調べて"]}, ("codex",), id="prompt"),
        pytest.param({"cmdline": ["codex", "mcp-server", "--config", "model=x"]}, ("codex mcp-server",), id="option-value"),
        pytest.param({"name": _DENIED, "cmdline": _DENIED}, ("codex",), id="executable-path-only"),
        pytest.param(
            {"name": _DENIED, "exe": _DENIED, "cmdline": ["/opt/codex/bin/codex", "exec"]},
            ("codex exec",),
            id="command-line-only",
        ),
        pytest.param({"name": _DENIED, "exe": _DENIED, "cmdline": _DENIED}, ("pid 40",), id="all-attributes-unavailable"),
        pytest.param(
            {"name": _DENIED, "exe": _DENIED, "cmdline": _DENIED, "uids": SimpleNamespace(real=1001)}, (), id="other-user"
        ),
        pytest.param({"name": _DENIED, "exe": _DENIED, "cmdline": _DENIED, "uids": _DENIED}, (), id="owner-unavailable"),
        pytest.param({"name": "sshd", "exe": _DENIED, "cmdline": ["sshd: user@pts/0"]}, (), id="unrelated-without-path"),
        pytest.param(
            {"name": "textlint", "exe": "/usr/bin/node", "cmdline": ["node", "scripts/notes.codex.md"]}, (), id="argument-name"
        ),
    ],
)
def test_process_is_identified_and_labeled_from_readable_attributes(
    monkeypatch: pytest.MonkeyPatch, info: dict[str, object], labels: tuple[str, ...]
) -> None:
    process = _process(40, ["codex"])
    process.info.update(info)
    _patch_processes(monkeypatch, [process])
    assert _labels() == labels


def test_child_of_session_is_not_daemon_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_processes(
        monkeypatch,
        [
            _process(10, [_DAEMON_EXE, "app-server", "--listen", "unix://", "--managed-daemon"]),
            _process(20, ["codex", "app-server", "--stdio"], exe="/bin/codex"),
            _process(21, ["codex-code-mode-host"], ppid=20, name="codex-code-mode-host"),
        ],
    )
    assert [(process.pid, process.role) for process in codex_processes.codex_processes()] == [
        (10, "managed-daemon"),
        (20, "session"),
        (21, "session"),
    ]


def test_node_package_update_loop_is_recognized(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = "/opt/node_modules/@openai/codex/bin/codex.js"
    _patch_processes(
        monkeypatch,
        [_process(30, ["node", entry, "app-server", "daemon", "pid-update-loop"], name="node", exe="/usr/bin/node")],
    )
    assert [process.role for process in codex_processes.codex_processes()] == ["update-loop"]


def test_windows_process_owner_and_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_processes, "os", SimpleNamespace(name="nt"))
    own = _process(20, ["codex.exe"], exe="C:/codex/releases/old/bin/codex.exe")
    own.info["username"] = "host\\user"
    other = _process(21, ["codex.exe"])
    other.info["username"] = "host\\other"
    _patch_enumeration(monkeypatch, [own, other], own=SimpleNamespace(username=lambda: "host\\user"))
    processes = codex_processes.codex_processes()
    assert len(processes) == 1
    assert processes[0].executable == "C:/codex/releases/old/bin/codex.exe"


def _inject_previous_generation(monkeypatch: pytest.MonkeyPatch, pid: int, *, name: str, exe: str) -> None:
    stale = psutil.Process(pid)
    monkeypatch.setattr(stale, "_name", name)
    monkeypatch.setattr(stale, "_exe", exe)
    monkeypatch.setitem(vars(psutil)["_pmap"], pid, stale)
    real_process_iter = isolation.unrestricted_process_iter

    def own_process(*args: typing.Any, **kwargs: typing.Any) -> list[psutil.Process]:
        return [item for item in real_process_iter(*args, **kwargs) if item.pid == pid]

    monkeypatch.setattr(psutil, "process_iter", own_process)


@pytest.mark.skipif(os.name == "nt", reason="実行ファイルへのシンボリックリンクと起動したPIDだけの走査がPOSIX前提のため")
@pytest.mark.parametrize("current_is_codex", [True, False], ids=["current-codex", "previous-generation-codex"])
def test_stale_enumeration_cache_does_not_change_classification(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, current_is_codex: bool
) -> None:
    monkeypatch.setattr(codex_processes, "os", SimpleNamespace(name="posix", getuid=os.getuid))
    launcher = tmp_path / "releases" / "new" / "bin" / "codex"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(sys.executable)
    executable = str(launcher) if current_is_codex else sys.executable
    child_command = [executable, "-c", "import time; time.sleep(60)"]
    with subprocess.Popen(child_command) as child:
        try:
            while True:
                observed = psutil.Process(child.pid)
                if observed.exe() == str(pathlib.Path(executable).resolve()) and observed.cmdline() == child_command:
                    break
                assert child.poll() is None, (
                    "子プロセスの起動状態を観測できない。child.poll()、observed.exe()、observed.cmdline()を"
                    "child_commandと比較して、子の早期終了と実行体・引数の不一致を切り分ける。"
                )
                time.sleep(0.01)
            current_exe = psutil.Process(child.pid).exe()
            if current_is_codex:
                _inject_previous_generation(monkeypatch, child.pid, name="python", exe="/previous/other")
            else:
                _inject_previous_generation(monkeypatch, child.pid, name="codex", exe="/previous/releases/old/bin/codex")
            found = codex_processes.codex_processes()
        finally:
            child.kill()
    if current_is_codex:
        assert [(process.pid, process.executable) for process in found] == [(child.pid, current_exe)]
    else:
        assert not found
