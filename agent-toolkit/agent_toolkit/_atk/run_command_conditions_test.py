import json
import os
import pathlib
import subprocess
import sys
import time

import pytest

from agent_toolkit._atk import run_command, verification_inputs
from agent_toolkit._common import inherited_venv
from agent_toolkit._testing import git_repository


def test_verify_command_reuses_before_claiming_the_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={".gitignore": ".cache/\n"}, commit_message="基準")
    (repo / ".cache").mkdir()
    (repo / ".cache" / "input").write_text("same", encoding="utf-8")
    clock = time.time_ns
    monkeypatch.setattr(verification_inputs.time, "time_ns", lambda: clock() + 2_000_000_000)
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: output)
    argv = [sys.executable, "-c", "from pathlib import Path; print(Path('.cache/input').read_text())"]
    saved, code, _failure = run_command.execute(argv, repo, 30)
    assert code == 0 and saved["verification_inputs"] is not None

    def unexpected_execution(*args: object, **kwargs: object) -> None:
        pytest.fail(f"保存結果を利用できる場合は再度実行しない: {args}, {kwargs}")

    monkeypatch.setattr(run_command, "execute", unexpected_execution)
    monkeypatch.setattr(sys, "argv", ["verify-command", "--reuse", saved["record_path"], "--", *argv])
    assert run_command.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["record_path"] == result["reused_from"] == saved["record_path"]
    assert "execution_conditions" not in result


def test_verify_command_applies_requested_timeout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"input": "same"}, commit_message="基準")
    monkeypatch.chdir(repo)
    argv = [sys.executable, "-c", "import time; time.sleep(0.5); print('verified')"]
    for limit, expected in (("0.05", 124), ("10", 0)):
        monkeypatch.setattr(sys, "argv", ["verify-command", "--timeout", limit, "--", *argv])
        assert run_command.main() == expected
        result = json.loads(capsys.readouterr().out)
        saved = json.loads(pathlib.Path(result["record_path"]).read_text(encoding="utf-8"))
        assert saved["timed_out"] is (expected == 124)


@pytest.mark.parametrize("name", ["local.conf", "data/.pytest_cache/local.conf"])
def test_ignored_input_changes_invalidate_clean_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={".gitignore": "local.conf\ndata/\n"}, commit_message="基準")
    ignored = repo / name
    ignored.parent.mkdir(parents=True, exist_ok=True)
    ignored.write_text("pass", encoding="utf-8")
    stable_time = max(ignored.stat().st_mtime_ns, ignored.stat().st_ctime_ns) + 2_000_000_000
    monkeypatch.setattr(run_command.time, "time_ns", lambda: stable_time)
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: output)
    argv = [sys.executable, "-c", f"import pathlib; raise SystemExit(pathlib.Path({name!r}).read_text() != 'pass')"]
    observed, code, _ = run_command.execute(argv, repo, 30)
    assert code == 0
    assert observed["record_path"] is not None
    record = pathlib.Path(observed["record_path"])
    assert run_command.reusable_success(record, argv, repo) is not None
    replacement = tmp_path / "replacement"
    replacement.write_text("fail", encoding="utf-8")
    replacement.replace(ignored)
    assert git_repository.git_output(repo, "status", "--porcelain") == ""
    assert run_command.reusable_success(record, argv, repo) is None
    assert subprocess.run(argv, cwd=repo, check=False).returncode == 1


@pytest.mark.parametrize(
    "change",
    [
        "added",
        "removed",
        "changed",
        "launch",
        "python-alias",
        "legacy",
        "output",
        "session",
        "session-removed",
        "tool-call",
        "tool-call-removed",
        "mise",
        "mise-removed",
        "launch-kind",
        "path",
    ],
)
def test_saved_success_explains_conditions_and_preserves_normalization(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"input": "same"}, commit_message="基準")
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: output)
    monkeypatch.setenv("UNKNOWN_VERIFICATION_INPUT", "before-value")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "before-session")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "before-owner")
    monkeypatch.setenv("CODEX_THREAD_ID", "before-thread")
    monkeypatch.setenv("CODEX_TOOL_CALL_ID", "before-tool-call")
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND", "delegate")
    monkeypatch.setenv("__MISE_SESSION", "before-mise-session")
    monkeypatch.setenv("__MISE_SHIM_FALLBACK_CHAIN", '{"pid":1,"handoffs":[]}')
    argv = [sys.executable, "-c", "print('verified')"]
    observed, code, failure = run_command.execute(argv, repo, 30)
    assert code == 0 and failure is None
    assert observed["record_path"] is not None
    path = pathlib.Path(observed["record_path"])
    assert "before-value" not in path.read_text(encoding="utf-8")
    assert run_command.reusable_success(path, argv, repo) is not None
    if change == "added":
        monkeypatch.setenv("NEW_VERIFICATION_INPUT", "after-value")
    elif change == "removed":
        monkeypatch.delenv("UNKNOWN_VERIFICATION_INPUT")
    elif change == "changed":
        monkeypatch.setenv("UNKNOWN_VERIFICATION_INPUT", "after-value")
    elif change == "launch":
        monkeypatch.setenv("UNKNOWN_VERIFICATION_INPUT", "launch-value")
        monkeypatch.setenv(
            inherited_venv.LAUNCH_RESTORE_KEY,
            json.dumps({"UNKNOWN_VERIFICATION_INPUT": ["before-value", "launch-value"]}),
        )
    elif change == "python-alias":
        executable = pathlib.Path(sys.executable)
        monkeypatch.setattr(sys, "executable", str(executable.parent) + os.sep + "." + os.sep + executable.name)
    elif change == "session":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "after-session")
        monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "after-owner")
        monkeypatch.setenv("CODEX_THREAD_ID", "after-thread")
    elif change == "session-removed":
        monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION")
    elif change == "tool-call":
        monkeypatch.setenv("CODEX_TOOL_CALL_ID", "after-tool-call")
    elif change == "tool-call-removed":
        monkeypatch.delenv("CODEX_TOOL_CALL_ID")
    elif change == "mise":
        monkeypatch.setenv("__MISE_SESSION", "after-mise-session")
        monkeypatch.setenv("__MISE_SHIM_FALLBACK_CHAIN", '{"pid":2,"handoffs":[]}')
    elif change == "mise-removed":
        monkeypatch.delenv("__MISE_SHIM_FALLBACK_CHAIN")
    elif change == "launch-kind":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND", "explore")
    elif change == "path":
        monkeypatch.setenv("PATH", str(tmp_path / "path-entry-value") + os.pathsep + os.environ["PATH"])
    elif change == "legacy":
        legacy = {**observed, "execution_conditions": "old-aggregate-without-details"}
        path.write_text(json.dumps(legacy), encoding="utf-8")
    else:
        assert observed["stdout_path"] is not None
        pathlib.Path(observed["stdout_path"]).unlink()
    reused = run_command.reusable_success(path, argv, repo)
    assert (reused is not None) == (change in {"launch", "python-alias", "session", "tool-call", "mise"})
    diagnostic = capsys.readouterr().err
    assert "before-value" not in diagnostic and "after-value" not in diagnostic and "launch-value" not in diagnostic
    if change == "tool-call-removed":
        assert "environment: 削除 CODEX_TOOL_CALL_ID" in diagnostic and "before-tool-call" not in diagnostic
    if change in {"added", "removed", "changed"}:
        assert "VERIFICATION_INPUT" in diagnostic
    if change == "session-removed":
        assert "environment: 削除 AGENT_TOOLKIT_OWNER_SESSION" in diagnostic and "before-owner" not in diagnostic
    if change == "mise-removed":
        assert "environment: 削除 __MISE_SHIM_FALLBACK_CHAIN" in diagnostic
    if change == "launch-kind":
        assert "environment: 変更 AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND" in diagnostic and "explore" not in diagnostic
    if change == "path":
        assert "environment: 変更 PATH" in diagnostic and "path-entry-value" not in diagnostic
    if change == "legacy":
        assert "内訳" in diagnostic


@pytest.mark.parametrize("written", [".textlintcache", "agent-toolkit/.launch-uv-cache/index", "data/input.txt"])
def test_tool_caches_written_by_the_check_keep_inputs_identified(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    """検証が書き換えるツールのキャッシュは入力に含めず、入力が実際に変わった時は理由を記録へ残す。  pyfltr: allow-comment"""
    repo = git_repository.init_repository(
        tmp_path / "repo",
        files={".gitignore": ".textlintcache\n.launch-uv-cache/\ndata/\n", "agent-toolkit/keep.txt": ""},
        commit_message="基準",
    )
    for name in (".textlintcache", "agent-toolkit/.launch-uv-cache/index", "data/input.txt"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("before", encoding="utf-8")
    stable_time = time.time_ns() + 2_000_000_000
    monkeypatch.setattr(run_command.time, "time_ns", lambda: stable_time)
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: output)
    argv = [sys.executable, "-c", f"import pathlib; pathlib.Path({written!r}).write_text('after-run')"]
    observed, code, _ = run_command.execute(argv, repo, 30)
    assert code == 0
    if written == "data/input.txt":
        assert observed["verification_inputs"] is None
        assert "実行の前後で検証入力が変わった" in observed["verification_inputs_failure"]
        assert str(repo / "data") in observed["verification_inputs_failure"]
    else:
        assert observed["verification_inputs"] is not None and "verification_inputs_failure" not in observed
        assert observed["record_path"] is not None
        assert run_command.reusable_success(pathlib.Path(observed["record_path"]), argv, repo) is not None


@pytest.mark.parametrize("change", ["reinstall", "upgrade"])
def test_virtual_environment_is_identified_by_installed_distributions(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """`uv run`によるeditableの再導入では同定値を保ち、導入内容が変わった時だけ再利用しない。  pyfltr: allow-comment"""
    repo = git_repository.init_repository(tmp_path / "repo", files={".gitignore": ".venv/\n"}, commit_message="基準")
    venv = repo / ".venv"
    distribution = venv / "lib" / "python3.15" / "site-packages" / "pkg-1.0.dist-info"
    distribution.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("version = 3.15\n", encoding="utf-8")
    (venv / "bin").mkdir()
    (venv / "bin" / "tool").write_text("script", encoding="utf-8")
    record = "bin/tool,sha256=a,6\npkg-1.0.dist-info/uv_cache.json,sha256={},10\npkg-1.0.dist-info/RECORD,,\n"
    (distribution / "RECORD").write_text(record.format("before"), encoding="utf-8")
    stable_time = time.time_ns() + 2_000_000_000
    monkeypatch.setattr(run_command.time, "time_ns", lambda: stable_time)
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: output)
    argv = [sys.executable, "-c", "pass"]
    observed, code, _ = run_command.execute(argv, repo, 30)
    assert code == 0 and observed["verification_inputs"] is not None
    (venv / "bin" / "tool").unlink()
    (venv / "bin" / "tool").write_text("script", encoding="utf-8")
    assert observed["record_path"] is not None
    if change == "reinstall":
        (distribution / "RECORD").write_text(record.format("after"), encoding="utf-8")
        assert run_command.reusable_success(pathlib.Path(observed["record_path"]), argv, repo) is not None
    else:
        (distribution / "RECORD").write_text(record.format("before").replace("sha256=a", "sha256=b"), encoding="utf-8")
        assert run_command.reusable_success(pathlib.Path(observed["record_path"]), argv, repo) is None


@pytest.mark.parametrize(
    ("name", "reused"),
    [
        ("AGENT_TOOLKIT_AGENTS_SERVER_LAUNCH_RECORD", True),
        ("UPDATE_DOTFILES_RUN_ID", True),
        ("ANTIGRAVITY_TRAJECTORY_ID", True),
        ("PATH", False),
        ("AGENT_TOOLKIT_CALLER_PLUGIN_ROOT", False),
    ],
)
def test_reuse_ignores_only_per_launch_values(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str, reused: bool
) -> None:
    """起動ごとに変わるだけの値の違いでは再利用し、検証の結果を変えうる値の違いでは再利用しない。  pyfltr: allow-comment"""
    repo = git_repository.init_repository(tmp_path / "repo", files={"input": "same"}, commit_message="基準")
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: output)
    original = os.environ.get(name, "")
    monkeypatch.setenv(name, original + os.pathsep + "first")
    argv = [sys.executable, "-c", "pass"]
    observed, code, _failure = run_command.execute(argv, repo, 30)
    assert code == 0
    monkeypatch.setenv(name, original + os.pathsep + "second")
    assert observed["record_path"] is not None
    assert (run_command.reusable_success(pathlib.Path(observed["record_path"]), argv, repo) is not None) is reused
    monkeypatch.delenv(name)
    assert run_command.reusable_success(pathlib.Path(observed["record_path"]), argv, repo) is None
