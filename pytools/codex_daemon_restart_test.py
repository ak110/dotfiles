import json
import os
import pathlib
import shlex
import subprocess
import sys
import typing

import pytest
from agent_toolkit._common import mcp_environment, process_tree

from pytools import codex_daemon_restart
from pytools._internal import codex_daemon_clients, codex_runtime, restart_codex_daemon


def _judge(monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    judgement = codex_daemon_clients.Judgement(
        typing.cast(codex_daemon_clients.Verdict, verdict), 100, method="試験", reason="理由"
    )
    monkeypatch.setattr(codex_daemon_clients, "judge", lambda: judgement)


def _restart_result(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]], result: tuple[int, str] | None) -> None:
    monkeypatch.setattr(codex_runtime, "find_runtime_launcher", lambda: "/bin/codex")

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str] | None:
        calls.append(args)
        return None if result is None else subprocess.CompletedProcess(args, result[0], result[1], "")

    monkeypatch.setattr(restart_codex_daemon.common, "run_subprocess", run)


@pytest.mark.parametrize(
    ("verdict", "check", "expected", "restarted"),
    [
        ("no-clients", False, 0, True),
        ("no-clients", True, 0, False),
        ("not-running", False, 0, False),
        ("clients", False, 2, False),
        ("executor-only", False, 2, False),
        ("working", False, 2, False),
        ("undetermined", False, 2, False),
    ],
)
def test_restarts_only_without_clients(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verdict: str,
    check: bool,
    expected: int,
    restarted: bool,
) -> None:
    calls: list[list[str]] = []
    _judge(monkeypatch, verdict)
    _restart_result(monkeypatch, calls, (0, 'progress\n{"status":"restarted"}\n'))
    assert codex_daemon_restart.main(["--check"] if check else []) == expected
    assert calls == ([["/bin/codex", "app-server", "daemon", "restart"]] if restarted else [])
    assert "判定:" in capsys.readouterr().out


@pytest.mark.parametrize("result", [(1, '{"status":"restarted"}'), (0, '{"status":"started"}'), (0, "not json"), None])
def test_restart_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], result: tuple[int, str] | None
) -> None:
    _judge(monkeypatch, "no-clients")
    _restart_result(monkeypatch, [], result)
    assert codex_daemon_restart.main([]) == 1
    assert "再起動の失敗" in capsys.readouterr().err


_MARKS = {
    "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
    "AGENT_TOOLKIT_OWNER_SESSION": "supervisor",
    "AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND": "delegate",
    "CODEX_THREAD_ID": "launching-thread",
}


def test_shared_daemon_environment_matches_the_common_conversation_strip() -> None:
    parent = {**_MARKS, "CODEX_HOME": "/codex", "LANG": "C.UTF-8", "HTTPS_PROXY": "http://proxy", "PWD": "/work"}
    expected = dict(parent)
    mcp_environment.strip_conversation_context(expected)
    assert codex_runtime.shared_daemon_environment(parent) == expected
    assert expected == {"CODEX_HOME": "/codex", "LANG": "C.UTF-8", "HTTPS_PROXY": "http://proxy"}


_RESTART_RUNNER = """
import sys
from pytools import codex_daemon_restart
from pytools._internal import codex_daemon_clients
judgement = codex_daemon_clients.Judgement("no-clients", 100, method="試験", reason="理由")
codex_daemon_clients.judge = lambda: judgement
sys.exit(codex_daemon_restart.main([]))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="代用codexをシェルスクリプトで置くため")
def test_restart_child_does_not_inherit_the_launching_conversation_marks(tmp_path: pathlib.Path) -> None:
    record = tmp_path / "environment.json"
    codex = tmp_path / "bin" / "codex"
    codex.parent.mkdir()
    script = (
        "import json,os,sys; json.dump(sorted(os.environ), open(sys.argv[1], 'w')); print(json.dumps({'status':'restarted'}))"
    )
    codex.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(script)} {shlex.quote(str(record))}\n",
        encoding="utf-8",
    )
    codex.chmod(0o755)
    runner = tmp_path / "runner.py"
    runner.write_text(_RESTART_RUNNER, encoding="utf-8")
    other = tmp_path / "other" / "codex"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    other.chmod(0o755)
    environment = dict(os.environ, **_MARKS, PATH=f"{other.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    environment["CODEX_INSTALL_DIR"] = str(codex.parent)
    environment["CODEX_RESTART_KEPT"] = "kept"
    result = process_tree.run_with_timeout(
        [sys.executable, str(runner)], capture_output=True, encoding="utf-8", env=environment, timeout=30
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    names = set(json.loads(record.read_text(encoding="utf-8")))
    assert "CODEX_RESTART_KEPT" in names
    assert not names & set(_MARKS)
