"""WindowsのOpenSSH（`ssh.exe`）経由でもリモートPOSIXシェルの引数引用が崩れないことを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from collections.abc import Sequence

import pytest

from agent_toolkit._atk import config
from agent_toolkit._atk.loop_state import place_status
from agent_toolkit._atk.serve import sessions_remote
from agent_toolkit._atk.serve.plans import remote as plans_remote
from agent_toolkit._atk.ssh import remote as serve_remote
from agent_toolkit._atk.ssh import ssh_mux

_SHELL_OPERATORS = frozenset({">", ">>", "<", "|", "&", "&&", "||", ";"})
_EXPECTED_WITH = [
    "watchdog>=6.0.0,!=7.0.0",
    "platformdirs>=4.0",
    "psutil>=7.2",
    "filelock>=3.30",
    "markdown-it-py[linkify]>=4.0.0",
    "pydantic>=2",
    "pyyaml",
]


def _msys_openssh_split(cmdline: str) -> list[str]:
    """Windowsの`list2cmdline`出力を受けるOpenSSH（MSYS/Cygwin系`ssh.exe`）の引数分割を模す。  pyfltr: allow-comment"""
    args: list[str] = []
    current: list[str] = []
    in_quote = False
    started = False
    index = 0
    while index < len(cmdline):
        char = cmdline[index]
        if in_quote:
            if char == "\\" and index + 1 < len(cmdline) and cmdline[index + 1] in {'"', "\\"}:
                current.append(cmdline[index + 1])
                index += 2
                continue
            if char == '"':
                in_quote = False
                index += 1
                continue
            current.append(char)
            index += 1
            continue
        if char in {" ", "\t"}:
            if started:
                args.append("".join(current))
                current = []
                started = False
            index += 1
            continue
        started = True
        if char == '"':
            in_quote = True
        else:
            current.append(char)
        index += 1
    if in_quote:
        raise ValueError("unclosed double quote on Windows command line")
    if started:
        args.append("".join(current))
    return args


def _windows_ssh_posix_tokens(remote_elements: Sequence[str]) -> list[str]:
    """`ssh`の末尾要素列をWindowsコマンドライン経由でリモートPOSIXシェル相当へ分解する。  pyfltr: allow-comment"""
    cmdline = subprocess.list2cmdline(["ssh", "remote-host", *remote_elements])
    ssh_argv = _msys_openssh_split(cmdline)
    remote_command = " ".join(ssh_argv[2:])
    lexer = shlex.shlex(remote_command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = False
    tokens = list(lexer)
    for token in tokens:
        if token in _SHELL_OPERATORS or any(op in token for op in (">", "<")) and "=" not in token:
            raise ValueError(f"shell redirection or operator leaked: {token!r} in {tokens!r}")
    return tokens


def _with_specs(tokens: Sequence[str]) -> list[str]:
    return [tokens[index + 1] for index, value in enumerate(tokens) if value == "--with"]


def test_simulator_rejects_legacy_unjoined_space_free_quoted_elements() -> None:
    expected = "unclosed double quote|No closing quotation|shell redirection"
    with pytest.raises(ValueError, match=expected):
        _windows_ssh_posix_tokens(["echo", '"a>=2"', "x"])
    legacy_remote = [*serve_remote._uv_run_python("3.15.2", offline=True), "-c", '"boot"', "serve"]
    with pytest.raises(ValueError, match=expected):
        _windows_ssh_posix_tokens(legacy_remote)
    legacy_mux = ["uv", "run", "--python", "3.15.2", "python", "-B", "-c", '"boot"']
    with pytest.raises(ValueError, match=expected):
        _windows_ssh_posix_tokens(legacy_mux)


def test_remote_command_argv_and_mux_server_argv_preserve_quoted_elements() -> None:
    remote_argv = serve_remote.remote_command_argv("boot", "serve", ["arg1"], python="3.15.2", offline=True)
    remote_tokens = _windows_ssh_posix_tokens(remote_argv)
    assert _with_specs(remote_tokens) == _EXPECTED_WITH
    assert remote_tokens[-4:] == ["-c", "boot", "serve", "arg1"]

    mux_argv = serve_remote.mux_server_argv("3.15.2")
    mux_tokens = _windows_ssh_posix_tokens(mux_argv)
    assert mux_tokens[-2:] == ["-c", serve_remote.MUX_SERVER_BOOTSTRAP]


@pytest.mark.asyncio
async def test_launch_and_single_shot_callers_preserve_quoted_elements(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_remote_commands: list[list[str]] = []

    async def fake_run_ssh(cmd: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        del timeout
        host_index = cmd.index("remote-host")
        tail = cmd[host_index + 1 :]
        if tail[:3] == ["uv", "python", "list"]:
            return 0, b'[{"implementation": "cpython", "version": "3.15.10"}]', b""
        captured_remote_commands.append(tail)
        tokens = _windows_ssh_posix_tokens(tail)
        code = tokens[tokens.index("-c") + 1]
        for line in code.split("; "):
            if "atk-remote-helper-started " in line:
                req = line.split("atk-remote-helper-started ", 1)[1].split("'", 1)[0]
                err = f"atk-remote-helper-started {req}\natk-remote-helper-finished {req} 0\n".encode()
                return 0, b'{"running": true, "place": "dev@remote-host", "system": "Linux"}', err
        return 0, b"{}", b""

    monkeypatch.setattr(serve_remote, "run_ssh", fake_run_ssh)
    serve_remote._remote_pythons.pop("remote-host", None)

    await serve_remote._launch("remote-host", (), ["-c", "pass"], timeout=10)
    await serve_remote.run_remote_helper("boot", "remote-host", "list", [], ssh_options=(), timeout=10, reuse_connection=False)
    await sessions_remote.default_ssh_runner("remote-host", "process-loop-running", [])
    await plans_remote.default_ssh_runner("remote-host", "list", [])

    mux_candidates: list[list[str]] = []

    async def fake_mux_pythons(_host: str, _deadline: float):
        yield "3.15.10"

    monkeypatch.setattr(serve_remote, "mux_pythons", fake_mux_pythons)
    async for cmd, _python in ssh_mux._ssh_commands("remote-host", 100.0):
        host_index = cmd.index("remote-host")
        mux_candidates.append(cmd[host_index + 1 :])

    assert len(captured_remote_commands) == 4
    for tail in captured_remote_commands:
        tokens = _windows_ssh_posix_tokens(tail)
        assert _with_specs(tokens) == _EXPECTED_WITH
    assert len(mux_candidates) == 1
    assert _windows_ssh_posix_tokens(mux_candidates[0])[-2:] == ["-c", serve_remote.MUX_SERVER_BOOTSTRAP]


def test_query_running_uses_fixed_single_shot_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_run_ssh(cmd: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        del timeout
        host_index = cmd.index("remote-host")
        tail = cmd[host_index + 1 :]
        if tail[:3] == ["uv", "python", "list"]:
            return 0, b'[{"implementation": "cpython", "version": "3.15.10"}]', b""
        tokens = _windows_ssh_posix_tokens(tail)
        assert _with_specs(tokens) == _EXPECTED_WITH
        code = tokens[tokens.index("-c") + 1]
        req = code.split("atk-remote-helper-started ", 1)[1].split("'", 1)[0]
        err = f"atk-remote-helper-started {req}\natk-remote-helper-finished {req} 0\n".encode()
        return 0, b'{"running": true, "place": "dev@remote-host", "system": "Linux"}', err

    monkeypatch.setattr(serve_remote, "run_ssh", fake_run_ssh)
    serve_remote._remote_pythons.pop("remote-host", None)

    answers = place_status.query_running(["remote-host"])
    assert answers["remote-host"] == place_status.Answer(True, "dev@remote-host", "Linux")


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt" or shutil.which("ssh") is None, reason="Windows実機のssh確認")
def test_windows_ssh_preserves_space_free_greater_than_when_host_reachable() -> None:
    candidates = config.parse_remote_hosts(config.resolve_mutable_setting("remote_hosts"))
    reachable: str | None = None
    for host in candidates:
        probe = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", host, "true"],
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0:
            reachable = host
            break
    if reachable is None:
        pytest.skip("BatchModeで到達可能なremote_hostsが設定されていない")
    remote_line = serve_remote._remote_command_line(
        ["python3", "-c", '"import sys; sys.stdout.write(sys.argv[1])"', '"pydantic>=2"']
    )
    completed = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", reachable, remote_line],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0
    assert completed.stdout == "pydantic>=2"
