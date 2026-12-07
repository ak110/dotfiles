"""hookの契約テスト。"""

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
from agent_toolkit._common import inherited_venv, plugin_environment, session_state
from agent_toolkit._hooks import notice
from agent_toolkit._hooks.pretooluse import warning_context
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
    """hook入力の会話識別子ごとに、同じ引数不整合の警告を1回だけ表示する。"""
    for identifier in ("first", "first", "second", None, None):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": identifier})))
        assert _hook.main(argv) == 0
        captured = capsys.readouterr()
        assert not captured.err and not captured.out


def test_every_hook_command_converts_launch_failure_to_non_blocking() -> None:
    """全hookの起動コマンドが、起動失敗を非遮断へ変換する末尾を持つ。"""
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


@pytest.mark.skipif(os.name == "nt", reason="登録コマンドをPOSIXシェルで検証する")
@pytest.mark.parametrize("definition", _HOOK_DEFINITIONS, ids=lambda path: path.name)
def test_registered_pretooluse_command_preserves_denial(definition, tmp_path) -> None:
    shell = shutil.which("sh")
    assert shell is not None
    command = json.loads(definition.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert len(_LAUNCHER.findall(command)) == 1
    command = _LAUNCHER.sub(lambda _match: shlex.quote(sys.executable) + " ", command, count=1)
    environment = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(_SCRIPT.parents[1]), "PLUGIN_ROOT": str(_SCRIPT.parents[1])}
    # 依存導入を実行せず、試験を実行中のPythonを準備済み環境の境界へ接続する。
    environment[plugin_environment.RUNTIME_DATA_ENV] = str(tmp_path / "runtime")
    selected = plugin_environment.project_environment(_SCRIPT.parents[1], environment)
    runner = plugin_environment.python_path(selected)
    runner.parent.mkdir(parents=True)
    runner.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n', encoding="utf-8")
    runner.chmod(0o700)
    (selected / ".agent-toolkit-dependencies-ready").write_text("ready\n", encoding="utf-8")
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
        env=environment,
        cwd=tmp_path,
    )
    assert result.returncode == 0
    assert not result.stderr
    specific = json.loads(result.stdout)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert expected in specific["permissionDecisionReason"]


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
    """処理の例外は入力のイベント名で出力契約に合う形へ返し、通知を受理しないイベントでは出力しない。"""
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
    """不正な会話IDの警告は、入力のイベント名で出力契約に合う形へ連結し、受理しないイベントでは出力しない。"""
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
        assert "会話IDが不正" not in result.stdout
    else:
        assert output["hookSpecificOutput"]["hookEventName"] == event_name
        assert "会話IDが不正" in output["hookSpecificOutput"]["additionalContext"]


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


@pytest.mark.parametrize(
    ("subcommand", "module_name", "function", "payload"),
    [
        ("pretooluse", "termination_evidence", "observe_tool", {"tool_name": "Read", "tool_input": {}}),
        ("posttooluse", "termination_evidence", "observe_tool", {"tool_name": "Read", "tool_input": {}}),
        ("user_prompt_submit", "termination_evidence", "observe_user", {"prompt": "確認する"}),
        ("user_prompt_submit", "work_contract", "observe_input", {"prompt": "確認する"}),
    ],
)
def test_internal_observation_failure_uses_one_marked_context(monkeypatch, subcommand, module_name, function, payload):
    """個別処理が捕捉する内部障害も、単一JSONの追加コンテキストへ配送する。"""
    module = importlib.import_module("agent_toolkit._hooks." + module_name)

    def fail(*_args, **_kwargs):
        raise OSError("観測の故障注入")

    monkeypatch.setattr(module, function, fail)
    result = _run_hook_in_process(subcommand, {"session_id": "internal-failure", **payload})
    assert result.returncode == 0
    assert not result.stderr
    response = json.loads(result.stdout)
    context = response["hookSpecificOutput"]["additionalContext"]
    assert f'source="{subcommand}" kind="warn"' in context
    assert "観測の故障注入" in context
    assert response.get("decision") != "block"


@pytest.mark.skipif(os.name == "nt", reason="POSIXシェルでの起動コマンドの終了コードを確かめる")
@pytest.mark.parametrize(("name", "command"), _definition_commands())
def test_hook_launch_failure_exits_with_non_blocking_code(tmp_path: pathlib.Path, name: str, command: str) -> None:
    """起動スクリプトが無い配布rootでhookを起動すると、非遮断の終了コード1で終わる。

    スクリプトが無いとPythonは終了コード2で終わり、ホストはPreToolUseなどの2を遮断として扱う。
    """
    del name
    shell = shutil.which("sh")
    assert shell is not None
    assert len(_LAUNCHER.findall(command)) == 1
    # uvの解決は実行環境（miseのshimなど）に左右されるため、同じPythonの起動に置き換えて末尾の変換だけを確かめる。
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
