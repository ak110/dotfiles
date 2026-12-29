import importlib
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys

import pytest

from agent_toolkit import hook as _hook
from agent_toolkit._agents_server import expiry_sweep
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import inherited_venv, plugin_environment, session_activity, session_state
from agent_toolkit._hooks import notice
from agent_toolkit._hooks.pretooluse import warning_context
from agent_toolkit._testing.hook_input_contract import build_hook_input
from agent_toolkit._testing.hook_output_contract import validate_hook_output
from agent_toolkit._testing.hook_support import _definition_commands
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_SCRIPT = pathlib.Path(__file__).resolve().parent / "hook.py"


_HOOK_DEFINITIONS = tuple(_SCRIPT.parents[1] / "hooks" / name for name in ("hooks.json", "hooks.codex.json"))


_HOOK_FAILURE_SUFFIX = " || exit 1"

_LAUNCHER = re.compile(r'uv run (?:--no-cache|--cache-dir "[^"]+") --no-config --no-project --python 3\.15 python ')


def test_entry_restores_launch_environment_for_children(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", "/plugin-root:/caller")
    monkeypatch.setenv(inherited_venv.LAUNCH_RESTORE_KEY, json.dumps({"PYTHONPATH": ["/caller", "/plugin-root:/caller"]}))
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert _hook.main(["unknown-command"]) == 0
    assert os.environ["PYTHONPATH"] == "/caller"
    assert inherited_venv.LAUNCH_RESTORE_KEY not in os.environ


@pytest.mark.parametrize("argv", [[], ["unknown-command"]])
def test_unknown_hook_warning_once_per_payload_session(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    for identifier in ("first", "first", "second", None, None):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": identifier})))
        assert _hook.main(argv) == 0
        captured = capsys.readouterr()
        assert not captured.err and not captured.out


def test_every_hook_command_converts_launch_failure_to_non_blocking() -> None:
    missing = [f"{name}: {command}" for name, command in _definition_commands() if not command.endswith(_HOOK_FAILURE_SUFFIX)]
    assert not missing


def _fake_uv(bin_dir: pathlib.Path) -> None:
    if os.name != "nt":
        uv = bin_dir / "uv"
        uv.write_text('#!/bin/sh\nexit "$FAKE_UV_EXIT"\n', encoding="utf-8")
        uv.chmod(0o700)
        return
    compiler = pathlib.Path(os.environ.get("WINDIR", r"C:\Windows"), r"Microsoft.NET\Framework64\v4.0.30319\csc.exe")
    if not compiler.is_file():
        pytest.skip(f"偽のuv.exeを作るcsc.exeが無い: {compiler}")
    source = bin_dir / "fake_uv.cs"
    source.write_text(
        'class P { static int Main() { return int.Parse(System.Environment.GetEnvironmentVariable("FAKE_UV_EXIT")); } }',
        encoding="utf-8",
    )
    subprocess.run(  # noqa: S603
        [str(compiler), "/nologo", f"/out:{bin_dir / 'uv.exe'}", str(source)], capture_output=True, check=True
    )


@pytest.mark.windows
@pytest.mark.parametrize(("uv_exit", "expected"), [(0, 0), (1, 1), (2, 1), (127, 1)])
def test_atk_hook_converts_launch_failure_to_non_blocking(tmp_path: pathlib.Path, uv_exit: int, expected: int) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_uv(bin_dir)
    entry = _SCRIPT.parents[1] / "scripts" / ("atk-hook.cmd" if os.name == "nt" else "atk-hook")
    result = subprocess.run(  # noqa: S603
        [str(entry), "pretooluse"],
        input="{}",
        capture_output=True,
        check=False,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_UV_EXIT": str(uv_exit)},
        text=True,
    )
    assert result.returncode == expected, result.stderr


@pytest.mark.windows
@pytest.mark.parametrize(("hook_exit", "expected"), [(0, 0), (1, 1), (2, 1)])
@pytest.mark.usefixtures("share_package_caches")
def test_atk_hook_waits_for_the_hook_under_a_path_with_spaces(tmp_path: pathlib.Path, hook_exit: int, expected: int) -> None:
    scripts = tmp_path / "plugin root" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("atk-hook", "atk-hook.cmd"):
        shutil.copy2(_SCRIPT.parents[1] / "scripts" / name, scripts / name)
    (scripts / "launch.py").write_text(
        "import json, sys\n"
        "print(json.dumps({'arguments': sys.argv[1:], 'input': json.load(sys.stdin)}))\n"
        "print('hook-error', file=sys.stderr)\n"
        f"raise SystemExit({hook_exit})\n",
        encoding="utf-8",
    )
    payload = {"cwd": str(tmp_path)}
    result = subprocess.run(  # noqa: S603
        [str(scripts / ("atk-hook.cmd" if os.name == "nt" else "atk-hook")), "pretooluse"],
        input=json.dumps(payload),
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == expected, result.stderr
    assert json.loads(result.stdout) == {"arguments": ["agent_toolkit/hook.py", "pretooluse"], "input": payload}
    assert "hook-error" in result.stderr


@pytest.fixture(name="hook_environment")
def _hook_environment(tmp_path: pathlib.Path) -> dict[str, str]:
    environment = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(_SCRIPT.parents[1]), "PLUGIN_ROOT": str(_SCRIPT.parents[1])}
    environment[plugin_environment.RUNTIME_DATA_ENV] = str(tmp_path / "runtime")
    selected = plugin_environment.project_environment(_SCRIPT.parents[1], environment)
    runner = plugin_environment.python_path(selected)
    runner.parent.mkdir(parents=True)
    runner.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n', encoding="utf-8")
    runner.chmod(0o700)
    (selected / ".agent-toolkit-dependencies-ready").write_text("ready\n", encoding="utf-8")
    return environment


@pytest.mark.skipif(os.name == "nt", reason="登録コマンドをPOSIXシェルで検証する")
@pytest.mark.parametrize("definition", _HOOK_DEFINITIONS, ids=lambda path: path.name)
def test_registered_pretooluse_command_preserves_denial(definition, tmp_path, hook_environment) -> None:
    shell = shutil.which("sh")
    assert shell is not None
    command = json.loads(definition.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert len(_LAUNCHER.findall(command)) == 1
    command = _LAUNCHER.sub(lambda _match: shlex.quote(sys.executable) + " ", command, count=1)
    payload = {
        "session_id": "registered-denial",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "pkill -f worker"},
    }
    expected = "pkill"
    result = subprocess.run(
        [shell, "-c", command],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env=hook_environment,
        cwd=tmp_path,
    )
    assert result.returncode == 0
    assert not result.stderr
    specific = json.loads(result.stdout)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert expected in specific["permissionDecisionReason"]


def _run_hook_entry(environment, payload, *arguments, shim_dir=None):
    entry = _SCRIPT.parents[1] / "scripts/atk-hook"
    if shim_dir is not None:
        entry = shutil.copy2(entry, shim_dir / "atk-hook")
    result = subprocess.run(
        [sys.executable, str(entry), *arguments],
        input=json.dumps(payload),
        capture_output=True,
        encoding="utf-8",
        check=False,
        env=environment,
        timeout=30,
    )
    assert result.returncode == 0 and not result.stderr, result.stderr
    return result.stdout


@pytest.mark.skipif(os.name == "nt", reason="準備済みPythonをPOSIXシェルで起動する")
@pytest.mark.parametrize(("event", "command"), [("SessionEnd", "session_end_cleanup"), ("Interrupt", "session_activity")])
def test_hook_without_worktree(event, command, tmp_path, hook_environment, monkeypatch):
    session = "removed-worktree"
    activity = session_activity.activity_directory() / f"{session}.json"
    work = tmp_path / "work"
    work.mkdir()
    session_activity.record_activity(build_hook_input("SessionStart", session_id=session, cwd=str(work)))
    assert activity.is_file()
    work.rmdir()
    if event == "SessionEnd":
        monkeypatch.setattr(expiry_sweep.steward, "spawn", lambda *_args, **_kwargs: None)
        expiry_sweep.launch(session)
    payload = build_hook_input(event, host="codex", session_id=session, cwd=str(work))
    assert not _run_hook_entry(hook_environment, payload, command, shim_dir=tmp_path if event == "Interrupt" else None)
    if event == "SessionEnd":
        assert not activity.exists()
    else:
        assert json.loads(activity.read_text(encoding="utf-8"))["actors"]["main"] == "waiting"


@pytest.mark.skipif(os.name == "nt", reason="準備済みPythonをPOSIXシェルで起動する")
@pytest.mark.parametrize("bundled", [True, False])
def test_antigravity_without_workspace_records_hook_timing(hook_environment, tmp_path, bundled):
    event = "PreInvocation"
    payload = build_hook_input(event, host="antigravity", **({"workspacePaths": []} if bundled else {}))
    session = payload["conversationId"]
    directory = managed_temp.resolve_session_temp(session)
    output = _run_hook_entry(hook_environment, payload, "antigravity", event, shim_dir=None if bundled else tmp_path)
    assert json.loads(output) == {}
    assert session_state.read_state(session)["agy_cwd"] == ""
    rows = [json.loads(line) for line in (directory / "hook-timings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {
        (row["stage"], row["status"])
        for row in rows
        if row["operation"] == "antigravity" and row["event"] == event and row["seconds"] >= 0
    } == {("handler", "ok"), ("total", "returned-zero")}


@pytest.mark.parametrize("subcommand", ["pretooluse", "posttooluse", "user_prompt_submit"])
@pytest.mark.parametrize("partial", [False, True])
def test_failure_merges_with_partial_output_as_one_json(monkeypatch, subcommand, partial) -> None:
    module = importlib.import_module(f"agent_toolkit._hooks.{subcommand}")

    def fail(_payload, **_kwargs):
        if partial:
            print(json.dumps({"hookSpecificOutput": {"additionalContext": "既存の通知"}}))
        raise RuntimeError("故障注入")

    monkeypatch.setattr(module, "main", fail)
    result = _run_hook_in_process(subcommand, {"session_id": "failure-merge"})
    assert result.returncode == 0
    assert not result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert 'source="hook" kind="warn"' in context
    assert "故障注入" in context
    assert ("既存の通知" in context) is partial


@pytest.mark.parametrize("event_name", ["PostToolUse", "PostToolUseFailure", "PermissionDenied"])
def test_failure_keeps_event_output_contract(monkeypatch, event_name: str) -> None:
    module = importlib.import_module("agent_toolkit._hooks.posttooluse")

    def fail(_payload, **_kwargs):
        raise RuntimeError("故障注入")

    monkeypatch.setattr(module, "main", fail)
    result = _run_hook_in_process("posttooluse", {"session_id": "failure-event", "hook_event_name": event_name})
    assert result.returncode == 0
    assert not result.stderr
    output = json.loads(result.stdout) if result.stdout.strip() else {}
    assert validate_hook_output(event_name, output) == []
    if event_name == "PermissionDenied":
        assert "故障注入" not in result.stdout
    else:
        assert output["hookSpecificOutput"]["hookEventName"] == event_name
        assert "故障注入" in output["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    ("subcommand", "event_name"),
    [
        ("pretooluse", "PreToolUse"),
        ("posttooluse", "PostToolUse"),
        ("posttooluse", "PostToolUseFailure"),
        ("posttooluse", "PermissionDenied"),
        ("user_prompt_submit", "UserPromptSubmit"),
    ],
)
@pytest.mark.parametrize("session_id", ["bad id/..", "valid-id\n"])
def test_invalid_session_id_warning_keeps_event_output_contract(subcommand: str, event_name: str, session_id: str) -> None:
    payload = {
        "session_id": session_id,
        "hook_event_name": event_name,
        "tool_name": "mcp__plugin_agent-toolkit_agents_server__kill",
        "tool_input": {"session_id": "missing"},
        "tool_response": {},
        "prompt": "続行します",
    }
    result = _run_hook_in_process(subcommand, payload)
    assert result.returncode == 0
    output = json.loads(result.stdout) if result.stdout.strip() else {}
    assert validate_hook_output(event_name, output) == []
    if event_name == "PermissionDenied":
        assert "セッションIDが不正" not in result.stdout
    else:
        assert output["hookSpecificOutput"]["hookEventName"] == event_name
        assert "セッションIDが不正" in output["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("session_id", ["bad id/..", "valid-id\n"])
def test_invalid_session_id_is_not_used_as_a_state_key(session_id: str) -> None:
    roots = {
        pathlib.Path.home(),
        *(pathlib.Path(value) for key, value in os.environ.items() if key.startswith(("XDG_", "TMP"))),
    }
    before = {path for root in roots if root.is_dir() for path in root.rglob("*")}

    result = _run_hook_in_process(
        "posttooluse",
        {
            "session_id": session_id,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {},
            "tool_response": {},
        },
    )

    assert result.returncode == 0
    created = {path for root in roots if root.is_dir() for path in root.rglob("*")} - before
    assert not [path for path in created if "bad" in str(path) or "valid-id" in str(path)]


def test_codex_stop_delivers_system_message_once(monkeypatch) -> None:
    module = importlib.import_module("agent_toolkit._hooks.stop")
    advisor = importlib.import_module("agent_toolkit._hooks.permission_denial_notice")
    format_notice = notice.formatter("stop-delivery")

    def evaluate(_payload, **_kwargs):
        return "notify", format_notice("通知本文")

    monkeypatch.setattr(module, "CODEX_CHECK_MODULE_NAMES", ("permission_denial_notice",))
    monkeypatch.setattr(advisor, "evaluate", evaluate)
    payload = {"session_id": "stop-notice", "turn_id": "turn"}
    result = _run_hook_in_process("stop", payload)
    assert result.returncode == 0 and not result.stderr
    assert "通知本文" in json.loads(result.stdout)["systemMessage"]
    assert session_state.read_state("stop-notice").get("notice_fingerprints")

    repeated = _run_hook_in_process("stop", payload)
    assert repeated.returncode == 0 and not repeated.stderr
    assert json.loads(repeated.stdout) == {}


def test_module_failure_never_records_previous_session(monkeypatch):
    original = importlib.import_module

    def fail(name, *args, **kwargs):
        if name == "agent_toolkit._hooks.pretooluse":
            raise ImportError("モジュール読込の故障注入")
        return original(name, *args, **kwargs)

    notice.set_warning_session_id("previous-payload")
    monkeypatch.setattr(importlib, "import_module", fail)
    result = _run_hook_in_process("pretooluse", {"session_id": "current-payload"})
    assert result.returncode == 0 and not result.stderr
    assert "モジュール読込の故障注入" in json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert session_state.read_state("current-payload")["notice_fingerprints"]
    assert not session_state.read_state("previous-payload").get("notice_fingerprints")


@pytest.mark.skipif(os.name == "nt", reason="POSIXシェルでの起動コマンドの終了コードを確かめる")
@pytest.mark.parametrize(("name", "command"), _definition_commands())
def test_hook_launch_failure_exits_with_non_blocking_code(tmp_path: pathlib.Path, name: str, command: str) -> None:
    del name
    shell = shutil.which("sh")
    assert shell is not None
    assert len(_LAUNCHER.findall(command)) == 1
    resolved = (
        _LAUNCHER.sub(lambda _match: shlex.quote(sys.executable) + " ", command, count=1)
        .replace("${CLAUDE_PLUGIN_ROOT}", str(tmp_path))
        .replace("${PLUGIN_ROOT}", str(tmp_path))
    )
    without_suffix = subprocess.run(  # noqa: S603
        [shell, "-c", resolved.removesuffix(_HOOK_FAILURE_SUFFIX)], input="{}", capture_output=True, text=True, check=False
    )
    completed = subprocess.run([shell, "-c", resolved], input="{}", capture_output=True, text=True, check=False)  # noqa: S603
    assert without_suffix.returncode == 2, without_suffix.stderr
    assert completed.returncode == 1, completed.stderr
    assert "launch.py" in completed.stderr


@pytest.mark.parametrize("decision", ["allow", "deny"])
@pytest.mark.parametrize("failure", ["session", "write", "length"])
def test_unavailable_final_codex_notice_respects_permission_decision(decision, failure, monkeypatch, tmp_path):
    location = tmp_path / ("x" * 1800) if failure == "length" else tmp_path
    monkeypatch.setattr(warning_context.managed_temp, "resolve_session_temp", lambda _session: location)

    def write(*_args, **_kwargs):
        if failure == "write":
            raise OSError("通知を保存できない")

    monkeypatch.setattr(warning_context, "atomic_write", write)
    payload = {"hook_event_name": "PreToolUse", "turn_id": "warning-test"}
    if failure != "session":
        payload["session_id"] = "warning-test"

    def emit(_payload: str) -> int:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": decision,
                        "additionalContext": "警告" * 1000,
                    },
                }
            )
        )
        return 0

    module = importlib.import_module("agent_toolkit._hooks.pretooluse")
    monkeypatch.setattr(module, "main", emit)
    result = _run_hook_in_process("pretooluse", payload)
    assert result.returncode == 0 and not result.stderr
    output = json.loads(result.stdout)
    assert validate_hook_output("PreToolUse", output) == []
    final = output["hookSpecificOutput"]
    assert final["permissionDecision"] == decision
    text = final["additionalContext"]
    if decision == "deny":
        assert "未適用を確認できた場合だけ" in text
    else:
        assert "元の操作は再発行せず" in text
        assert "未適用を確認できた場合だけ" not in text
