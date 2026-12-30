import contextlib
import json
import logging
import os
import runpy
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest import mock

import psutil
import pytest
from agent_toolkit._common import process_tree
from agent_toolkit._testing import helpers

from pytools._internal import (
    codex_hook_trust,
    install_codex_plugins,
)
from pytools._internal.install_codex_plugins_test_helpers import (
    _REAL_HOOKS_LIST,
    _hook_entry,
    _installed_state,
    _local_marketplace,
    _set_json_responses,
    _write_claude_plugin_root,
)
from pytools._internal.install_codex_plugins_test_helpers import _empty_unused_plugins as _empty_unused_plugins
from pytools._internal.install_codex_plugins_test_helpers import plugin_env_fixture as plugin_env_fixture

if sys.platform == "win32":
    from agent_toolkit._testing import windows_tokens


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("launch", "missing-codex"),
        ("timeout", "タイムアウト"),
        ("eof", "EOF"),
        ("rpc", "-32601"),
        ("recheck-error", "-32601"),
        ("untrusted", None),
        ("trusted", None),
    ],
)
def test_hook_trust_after_app_server_exchange(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, scenario: str, reason: str | None
) -> None:
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    source = plugin_env / "agent-toolkit-codex"
    cache = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.3"
    hook_path = "hooks/hooks.codex.json"
    (source / "hooks").mkdir()
    (source / hook_path).write_text("{}", encoding="utf-8")
    shutil.copytree(cache, source, dirs_exist_ok=True)
    shutil.copytree(source, cache, dirs_exist_ok=True)
    hook = _hook_entry(
        key=f"agent-toolkit@ak110-dotfiles:{hook_path}:SessionStart:0:0",
        sourcePath=str(cache / hook_path),
        currentHash=f"sha256:{'1' * 64}/{codex_hook_trust.bundle_hash(cache)}",
    )
    child_code = """
import json, sys
scenario, hook = sys.argv[1], json.loads(sys.argv[2])
written = False
for line in sys.stdin:
    request = json.loads(line)
    if scenario == 'timeout':
        sys.stdin.read()
        break
    if scenario == 'eof':
        break
    if 'id' not in request:
        continue
    method = request['method']
    reply = {'id': request['id'], 'result': {}}
    if method == 'hooks/list':
        if scenario == 'rpc' or (written and scenario == 'recheck-error'):
            reply = {'id': request['id'], 'error': {'code': -32601, 'message': 'Method not found'}}
        else:
            if written:
                hook['trustStatus'] = scenario
            reply['result'] = {'data': [{'hooks': [hook]}]}
    elif method == 'config/batchWrite':
        written = True
        reply['result'] = {'status': 'ok'}
    print(json.dumps(reply), flush=True)
"""
    real_popen = subprocess.Popen

    def popen(_argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        if scenario == "launch":
            raise FileNotFoundError("missing-codex")
        return real_popen([sys.executable, "-c", child_code, scenario, json.dumps(hook)], **kwargs)

    monkeypatch.setattr(install_codex_plugins, "_hooks_list", _REAL_HOOKS_LIST)
    monkeypatch.setattr(subprocess, "Popen", popen)
    if scenario == "timeout":
        monkeypatch.setattr(install_codex_plugins, "_TIMEOUT", 0.1)
    outcome = install_codex_plugins.run()
    assert outcome.failure is None
    if reason is not None:
        assert any(record.levelno == logging.WARNING and reason in record.getMessage() for record in caplog.records)
        (notice,) = outcome.notices
        assert notice.command == "/hooks" and "信頼状態を確認できません" in notice.message
    elif scenario == "trusted":
        assert not outcome.notices
    else:
        (notice,) = outcome.notices
        assert notice.command == "/hooks" and "未信頼" in notice.message


@pytest.mark.parametrize("respond", [True, False])
def test_hooks_list_closes_real_stdout_after_response_or_eof(monkeypatch: pytest.MonkeyPatch, respond: bool) -> None:
    child_code = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if not int(sys.argv[1]):
        break
    if message.get('method') == 'initialize':
        print(json.dumps({'id': message['id'], 'result': {}}), flush=True)
    elif message.get('method') == 'hooks/list':
        print(json.dumps({'id': message['id'], 'result': {'data': []}}), flush=True)
"""
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[str]] = []

    def popen(_argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:

        process = real_popen([sys.executable, "-c", child_code, str(int(respond))], **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", popen)
    assert _REAL_HOOKS_LIST() == ({"data": []} if respond else None)
    assert len(children) == 1
    child = children[0]
    assert child.poll() == 0
    assert child.stdout is not None and child.stdout.closed
    assert child.stdin is not None and child.stdin.closed


@pytest.mark.windows
def test_hooks_list_goes_on_when_app_server_exits_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    def popen(_argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        process = real_popen([sys.executable, "-c", "raise SystemExit(1)"], **kwargs)
        return process

    monkeypatch.setattr(subprocess, "Popen", popen)
    assert _REAL_HOOKS_LIST() is None


@pytest.mark.windows
def test_hooks_list_stops_a_child_left_by_an_exited_app_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    real_popen = subprocess.Popen
    recorded = tmp_path / "pid"
    child_code = """
import pathlib, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL)
recorded = pathlib.Path(sys.argv[1])
recorded.with_suffix(".tmp").write_text(str(child.pid))
recorded.with_suffix(".tmp").replace(recorded)
sys.stdin.readline()
print("{}", flush=True)
sys.stdin.read()
"""

    def popen(_argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        process = real_popen([sys.executable, "-c", child_code, str(recorded)], **kwargs)
        while helpers.read_published(recorded) is None and process.poll() is None:
            time.sleep(0.01)
        return process

    monkeypatch.setattr(install_codex_plugins, "_TIMEOUT", 1)
    monkeypatch.setattr(subprocess, "Popen", popen)
    assert _REAL_HOOKS_LIST() is None
    # 止めた子をinitが回収するまでの短い間は、PIDがゾンビとして残る。 pyfltr: allow-comment(外部制約)
    with contextlib.suppress(psutil.NoSuchProcess):
        assert psutil.Process(int(recorded.read_text(encoding="utf-8"))).status() == psutil.STATUS_ZOMBIE


def test_hooks_list_reports_unreclaimed_app_server_instead_of_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    def popen(_argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        return real_popen([sys.executable, "-c", "import sys; sys.stdin.read()"], **kwargs)

    def stop_root_only(process: subprocess.Popen[str], **_kwargs: Any) -> process_tree.ReclaimError:

        process.kill()
        process.wait()
        return process_tree.ReclaimError(["1234: app-server child"], [], context="試験")

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(install_codex_plugins, "_TIMEOUT", 0.1)
    monkeypatch.setattr(process_tree, "stop_owned_process", stop_root_only)
    with pytest.raises(process_tree.ReclaimError):
        _REAL_HOOKS_LIST()


@pytest.mark.parametrize("status", [psutil.STATUS_DISK_SLEEP, psutil.STATUS_RUNNING])
def test_hooks_list_keeps_the_answer_only_when_the_exit_is_merely_late(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    child_code = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if "id" in message:
        print(json.dumps({"id": message["id"], "result": {"data": []}}), flush=True)
"""
    real_popen = subprocess.Popen

    def popen(_argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        return real_popen([sys.executable, "-c", child_code], **kwargs)

    def leave_root(process: subprocess.Popen[str], **_kwargs: Any) -> process_tree.ReclaimError:
        process.kill()
        process.wait()
        left = mock.Mock(pid=process.pid)
        left.is_running.return_value = True
        left.status.return_value = status
        return process_tree.ReclaimError([f"{process.pid}: 回収未確認"], [left], context="試験")

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(process_tree, "stop_owned_process", leave_root)
    if status == psutil.STATUS_DISK_SLEEP:
        assert _REAL_HOOKS_LIST() == {"data": []}
    else:
        with pytest.raises(process_tree.ReclaimError):
            _REAL_HOOKS_LIST()


@pytest.mark.parametrize(
    "failure",
    [
        "marketplaceName",
        "name",
        "version",
        "not-list",
        "not-item",
        "null-version",
        "path-version",
        "missing-root",
        "drive-marketplace",
        "wrong-name",
        "os-error",
        "timeout",
    ],
)
def test_external_hook_codex_inventory_failure_identifies_host_and_command(tmp_path, monkeypatch, capsys, failure):
    script = Path(__file__).resolve().parents[2] / "agent-toolkit/scripts/atk-hook"
    shim = runpy.run_path(str(script))
    monkeypatch.setitem(shim["main"].__globals__, "__file__", str(tmp_path / "atk-hook"))
    monkeypatch.setattr(sys, "argv", ["atk-hook", "PreToolUse"])
    monkeypatch.delenv("PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    item = {
        "pluginId": "agent-toolkit@ak110-dotfiles",
        "enabled": True,
        "marketplaceName": "ak110-dotfiles",
        "name": "agent-toolkit",
        "version": "1.0",
    }
    if failure in item:
        item.pop(failure)
    if failure == "null-version":
        item["version"] = None
    elif failure == "path-version":
        item["version"] = "../outside"
    elif failure == "drive-marketplace":
        item["marketplaceName"] = "C:"
    elif failure == "wrong-name":
        item["name"] = "other"
    installed: object = {} if failure == "not-list" else [None] if failure == "not-item" else [item]

    def run(args, **_kwargs):
        if args[0] == "codex" and failure == "os-error":
            raise OSError("取得失敗")
        if args[0] == "codex" and failure == "timeout":
            raise subprocess.TimeoutExpired(args, 15)
        return subprocess.CompletedProcess(args, 0, json.dumps([] if args[0] == "claude" else {"installed": installed}), "")

    monkeypatch.setattr(subprocess, "run", run)
    assert shim["main"]() == 1
    message = capsys.readouterr().err
    assert "Codex" in message
    assert "codex plugin list --json" in message


@pytest.mark.parametrize("failure", ["acquisition", "json", "scope", "disabled", "ambiguous", "missing"])
def test_external_hook_reports_the_claude_cause_and_command(tmp_path, monkeypatch, capsys, failure):
    script = Path(__file__).resolve().parents[2] / "agent-toolkit/scripts/atk-hook"
    shim = runpy.run_path(str(script))
    monkeypatch.setitem(shim["main"].__globals__, "__file__", str(tmp_path / "atk-hook"))
    monkeypatch.setattr(sys, "argv", ["atk-hook", "PreToolUse"])
    monkeypatch.delenv("PLUGIN_ROOT", raising=False)
    item = {
        "id": "agent-toolkit@ak110-dotfiles",
        "scope": "user",
        "enabled": failure != "disabled",
        "installPath": str(tmp_path / "missing"),
    }
    if failure == "scope":
        item.update(scope="project", projectPath=str(tmp_path / "other"))
    installed = [item, item.copy()] if failure == "ambiguous" else [item]

    def run(args, **_kwargs):
        assert args == ["claude", "plugin", "list", "--json"]
        return subprocess.CompletedProcess(
            args, 1 if failure == "acquisition" else 0, "not-json" if failure == "json" else json.dumps(installed), ""
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert shim["main"]() == 1
    message = capsys.readouterr().err
    assert "Claude Code" in message
    assert "claude plugin list --json" in message
    assert "Codexのプラグイン一覧" not in message
    assert "同じフックを再実行" in message


@pytest.mark.parametrize("placement", ["bundled", "installed-new", "installed-legacy"])
def test_hook_wrapper_forwards_event_and_exit(plugin_env: Path, monkeypatch: pytest.MonkeyPatch, placement: str) -> None:
    del plugin_env
    source = Path(__file__).resolve().parents[2] / "agent-toolkit/scripts/atk-hook"
    root = source.parent.parent
    wrapper = source
    if placement != "bundled":
        wrapper = install_codex_plugins._hook_bin() / "atk-hook"
        shutil.copyfile(source, wrapper)
        root = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.3"
        if placement == "installed-new":
            (root / "scripts").mkdir()
            (root / "scripts/launch.py").write_text("# launcher\n", encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setenv("CODEX_HOME", str(install_codex_plugins.CODEX_HOME))
    monkeypatch.setattr(sys, "argv", [str(wrapper), "pretooluse"])

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[0] == "claude":
            return subprocess.CompletedProcess(args, 0, "[]", "")
        calls.append(args)
        return subprocess.CompletedProcess(
            args,
            0,
            json.dumps(
                {
                    "installed": [
                        {
                            "pluginId": "agent-toolkit@ak110-dotfiles",
                            "name": "agent-toolkit",
                            "marketplaceName": "ak110-dotfiles",
                            "version": "1.2.3",
                            "enabled": True,
                        }
                    ]
                }
            ),
            "",
        )

    def call(args: list[str]) -> int:
        calls.append(args)
        return 7

    def execute(_executable: str, args: list[str]) -> None:
        calls.append(args)
        raise SystemExit(7)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "call", call)
    monkeypatch.setattr(os, "execv", execute)

    with pytest.raises(SystemExit, match="7"):
        raise SystemExit(runpy.run_path(str(wrapper))["main"]())

    if placement == "bundled":
        assert len(calls) == 1
    else:
        assert calls[0] == ["codex", "plugin", "list", "--json", "--marketplace", "ak110-dotfiles"]
        assert len(calls) == 2
    if placement == "installed-legacy":
        assert calls[-1] == [
            "uv",
            "run",
            "--project",
            str(root),
            "--locked",
            "--no-default-groups",
            str(root / "agent_toolkit/hook.py"),
            "pretooluse",
        ]
    else:
        assert calls[-1] == [sys.executable, str(root / "scripts/launch.py"), "agent_toolkit/hook.py", "pretooluse"]


@pytest.mark.windows
def test_hook_wrapper_restores_missing_pinned_root_from_release_of_same_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    if sys.platform == "win32":
        windows_tokens.create_profile_directory(home)
        monkeypatch.setenv("USERPROFILE", str(home))
    wrapper = home / ".local/bin/atk-hook"
    wrapper.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).resolve().parents[2] / "agent-toolkit/scripts/atk-hook", wrapper)
    version = "1.2.2"
    releases = home / "dotfiles/.local-plugin-marketplace/releases"
    held, current = releases / "held/agent-toolkit", releases / "current/agent-toolkit"
    _write_claude_plugin_root(held, version)
    _write_claude_plugin_root(current, "1.2.3")
    (held / ".venv").mkdir()
    installed = [
        {
            "id": "agent-toolkit@ak110-dotfiles",
            "scope": "user",
            "enabled": True,
            "installPath": str(home / ".claude/plugins/cache/ak110-dotfiles/agent-toolkit/1.2.3"),
            "readFromFolder": str(current),
        }
    ]
    pinned = home / ".codex/plugins/cache/ak110-dotfiles/agent-toolkit" / version
    calls: list[list[str]] = []
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("PLUGIN_ROOT", str(pinned))
    monkeypatch.setattr(sys, "argv", [str(wrapper), "pretooluse"])

    def execute(_executable: str, args: list[str]) -> None:
        calls.append(args)
        raise SystemExit(0)

    monkeypatch.setattr(os, "execv", execute)
    monkeypatch.setattr(subprocess, "call", lambda args: execute("", args))
    monkeypatch.setattr(
        subprocess, "run", lambda args, **_kwargs: subprocess.CompletedProcess(args, 0, json.dumps(installed), "")
    )

    with pytest.raises(SystemExit, match="0"):
        raise SystemExit(runpy.run_path(str(wrapper))["main"]())

    assert (pinned / "marker").read_text(encoding="utf-8") == version
    if sys.platform == "win32":
        assert windows_tokens.readable_without_administrators(pinned / "marker")
    assert not (pinned / ".venv").exists()
    assert calls == [[sys.executable, str(pinned / "scripts/launch.py"), "agent_toolkit/hook.py", "pretooluse"]]


def test_hook_wrapper_uses_current_claude_install_when_same_version_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    wrapper = home / ".local/bin/atk-hook"
    wrapper.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).resolve().parents[2] / "agent-toolkit/scripts/atk-hook", wrapper)
    releases = home / "dotfiles/.local-plugin-marketplace/releases"
    current = releases / "current/agent-toolkit"
    _write_claude_plugin_root(current, "1.2.3")
    for incomplete in (".trash-old-1-1", ".staging-1"):
        _write_claude_plugin_root(releases / incomplete / "agent-toolkit", "1.2.2")
    installed = [{"id": "agent-toolkit@ak110-dotfiles", "scope": "user", "enabled": True, "readFromFolder": str(current)}]
    pinned = home / ".codex/plugins/cache/ak110-dotfiles/agent-toolkit/1.2.2"
    calls: list[list[str]] = []
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("PLUGIN_ROOT", str(pinned))
    monkeypatch.setattr(sys, "argv", [str(wrapper), "pretooluse"])

    def execute(_executable: str, args: list[str]) -> None:
        calls.append(args)
        raise SystemExit(0)

    monkeypatch.setattr(os, "execv", execute)

    def run(args, **_kwargs):
        assert args == ["claude", "plugin", "list", "--json"]
        return subprocess.CompletedProcess(args, 0, json.dumps(installed), "")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(SystemExit, match="0"):
        raise SystemExit(runpy.run_path(str(wrapper))["main"]())

    assert not pinned.exists()
    assert calls == [[sys.executable, str(current / "scripts/launch.py"), "agent_toolkit/hook.py", "pretooluse"]]


__all__ = ["plugin_env_fixture"]
