"""pytools._internal.plugin_warmup のテスト。

warmup の失敗経路が、外部コマンドの標準エラーと標準出力を診断へ伝播することを検証する。
終了コードと経過時間だけの診断では、依存解決の失敗本文が永続ログにも traceback にも
現れず、ユーザーと後続の調査主体が原因へ到達できない。
"""

# pylint: disable=protected-access

import asyncio
import logging
import pathlib
import sys

import psutil
import pytest
from agent_toolkit._testing import late_descendant

from pytools._internal import common as _common
from pytools._internal import plugin_warmup as _plugin_warmup

from ._test_helpers import _FakeResult

_STDERR_BODY = "ModuleNotFoundError: No module named 'agent_toolkit'"
_STDOUT_BODY = "Resolved 0 packages"


def _target(tmp_path: pathlib.Path) -> pathlib.Path:
    entry = tmp_path / "plugin-root" / "agent_toolkit" / "entry.py"
    entry.parent.mkdir(parents=True)
    entry.write_text("", encoding="utf-8")
    root = entry.parents[1]
    launcher = root / "scripts" / "launch.py"
    launcher.parent.mkdir()
    launcher.write_text("# /// script\n# ///\n", encoding="utf-8")
    (root / "scripts" / "launch.py.lock").write_text("version = 1\n", encoding="utf-8")
    return entry


@pytest.mark.parametrize("new_distribution", [False, True])
@pytest.mark.parametrize("nested_entry", [False, True])
def test_warmup_uses_current_launcher_for_each_installed_distribution(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, new_distribution: bool, nested_entry: bool
) -> None:
    path = _target(tmp_path)
    root = path.parents[1]
    launcher = root / "scripts/launch.py"
    if nested_entry:
        nested = path.parent / "_common" / path.name
        nested.parent.mkdir()
        path.rename(nested)
        path = nested
    if not new_distribution:
        launcher.unlink()
    calls = []

    def run(args: list[str], **kwargs: object) -> _FakeResult:
        calls.append((args, kwargs))
        return _FakeResult(returncode=0)

    monkeypatch.setattr(_common, "run_subprocess", run)
    python = tmp_path / "host" / "python"
    assert _plugin_warmup.warmup(path, python, tag="warmup", arguments=("--check-dependencies",))
    args, options = calls[0]
    assert len(calls) == 2
    assert options["timeout"] == 660.0
    assert args[-2:] == ["--prepare", str(path)]
    assert calls[1][0][-2:] == [str(path), "--check-dependencies"]
    current_launcher = pathlib.Path(_plugin_warmup.plugin_environment.__file__).resolve().parents[2] / "scripts/launch.py"
    bootstrap = [
        str(python),
        str(current_launcher),
        "--project",
        str(root),
    ]
    assert args == [*bootstrap, "--prepare", str(path)]
    assert calls[1][0] == [*bootstrap, str(path), "--check-dependencies"]


def test_nonzero_exit_reports_captured_output(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        _common,
        "run_subprocess",
        lambda *_args, **_kwargs: _FakeResult(returncode=1, stdout=_STDOUT_BODY, stderr=_STDERR_BODY),
    )
    path = _target(tmp_path)

    with caplog.at_level(logging.WARNING):
        assert _plugin_warmup.warmup(path, pathlib.Path("python"), tag="warmup") is False

    assert f"stderr: {_STDERR_BODY}" in caplog.text
    assert f"stdout: {_STDOUT_BODY}" in caplog.text
    assert "exit 1" in caplog.text


def test_missing_result_reports_execution_failure(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """結果を得られない場合は、コマンドの実行に失敗したことを警告へ含めて構築できなかったことを返す。"""
    monkeypatch.setattr(_common, "run_subprocess", lambda *_args, **_kwargs: None)
    path = _target(tmp_path)
    expected = _common.format_cli_error(None)

    with caplog.at_level(logging.WARNING):
        assert _plugin_warmup.warmup(path, pathlib.Path("python"), tag="warmup") is False

    assert expected in caplog.text
    assert "exit codeなし" in caplog.text


def test_success_does_not_report_captured_output(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        _common,
        "run_subprocess",
        lambda *_args, **_kwargs: _FakeResult(returncode=0, stdout=_STDOUT_BODY, stderr=_STDERR_BODY),
    )
    path = _target(tmp_path)

    with caplog.at_level(logging.WARNING):
        assert _plugin_warmup.warmup(path, pathlib.Path("python"), tag="warmup") is True

    assert caplog.text == ""


def test_run_prepares_shared_dependency_environment_once(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _target(tmp_path / "first")
    second = _target(tmp_path / "second")
    calls: list[list[str]] = []
    bootstraps: list[tuple[pathlib.Path, pathlib.Path]] = []

    monkeypatch.setattr(_plugin_warmup.common, "resolve_executable", lambda *_args, **_kwargs: pathlib.Path("/host/uv"))
    monkeypatch.setattr(_plugin_warmup, "_resolve_python", lambda *_args: pathlib.Path("/host/python"))
    monkeypatch.setattr(
        _plugin_warmup.plugin_environment, "project_environment", lambda *_args, **_kwargs: pathlib.Path("/shared/environment")
    )
    original_bootstrap = _plugin_warmup._bootstrap

    def record_bootstrap(path: pathlib.Path, python: pathlib.Path) -> list[str]:
        bootstraps.append((path, python))
        return original_bootstrap(path, python)

    def run_subprocess(command: list[str], **_kwargs: object) -> _FakeResult:
        calls.append(command)
        return _FakeResult(returncode=0)

    monkeypatch.setattr(_plugin_warmup, "_bootstrap", record_bootstrap)
    monkeypatch.setattr(_plugin_warmup.common, "run_subprocess", run_subprocess)
    result = _plugin_warmup.run(lambda: [first, second], tag="warmup")

    assert result.failure is None
    prepare_count = sum("--prepare" in command for command in calls)
    check_count = sum("--prepare" not in command for command in calls)
    assert bootstraps == [(first, pathlib.Path("/host/python")), (second, pathlib.Path("/host/python"))]
    assert prepare_count == 1
    assert check_count == 2


@pytest.mark.parametrize("count", [0, 1, 3])
@pytest.mark.parametrize("different_keys", [False, True])
def test_prepare_targets_groups_dependencies_and_preserves_roots(tmp_path, monkeypatch, count, different_keys):
    paths = [_target(tmp_path / str(index)) for index in range(count)]
    monkeypatch.setattr(_plugin_warmup, "_resolve_uv", lambda: pathlib.Path("uv"))
    monkeypatch.setattr(_plugin_warmup, "_find_python", lambda _uv: pathlib.Path(sys.executable))
    monkeypatch.setattr(
        _plugin_warmup.plugin_environment,
        "project_environment",
        lambda root, *_args, **_kwargs: root if different_keys else pathlib.Path("shared"),
    )
    calls = []

    def prepare(command, **_kwargs):
        calls.append(command)
        return _FakeResult(returncode=0)

    monkeypatch.setattr(_plugin_warmup.common, "run_subprocess", prepare)
    commands = _plugin_warmup.prepare_targets(lambda: paths, tag="test").commands
    assert [command[-1] for command in commands] == list(map(str, paths))
    assert len(calls) == (count if different_keys else min(count, 1))
    assert all(command[-2] == "--prepare" for command in calls)


def test_failed_prepare_does_not_retry_same_key_or_skip_other_environment(tmp_path, monkeypatch):
    """共有環境の準備失敗は同じkeyのrootだけを除外し、独立環境は確認できる。"""
    paths = [_target(tmp_path / str(index)) for index in range(3)]
    monkeypatch.setattr(_plugin_warmup, "_resolve_uv", lambda: pathlib.Path("uv"))
    monkeypatch.setattr(_plugin_warmup, "_find_python", lambda _uv: pathlib.Path(sys.executable))
    monkeypatch.setattr(
        _plugin_warmup.plugin_environment,
        "project_environment",
        lambda root, *_args, **_kwargs: pathlib.Path("other" if root == paths[-1].parents[1] else "shared"),
    )
    calls = []

    def prepare(command, **_kwargs):
        calls.append(command)
        return _FakeResult(returncode=0) if command[-1] == str(paths[-1]) else _FakeResult(returncode=9, stderr="lock denied")

    monkeypatch.setattr(_plugin_warmup.common, "run_subprocess", prepare)
    prepared = _plugin_warmup.prepare_targets(lambda: paths, tag="test")
    assert len(calls) == 2
    assert [command[-1] for command in prepared.commands] == [str(paths[-1])]
    assert len(prepared.failures) == 2
    for path, failure in zip(paths[:2], prepared.failures, strict=True):
        assert str(path) in failure and "--prepare" in failure and "lock denied" in failure


def test_ready_environment_skips_prepare_but_keeps_all_targets_for_dependency_checks(tmp_path, monkeypatch):
    paths = [_target(tmp_path / name) for name in ("first", "second", "new")]
    ready, missing = tmp_path / "ready", tmp_path / "missing"
    monkeypatch.setattr(_plugin_warmup, "_resolve_uv", lambda: pathlib.Path("uv"))
    monkeypatch.setattr(_plugin_warmup, "_find_python", lambda _uv: pathlib.Path(sys.executable))
    monkeypatch.setattr(
        _plugin_warmup.plugin_environment,
        "project_environment",
        lambda root, *_args, **_kwargs: missing if root == paths[-1].parents[1] else ready,
    )
    monkeypatch.setattr(
        _plugin_warmup.plugin_environment,
        "prepared_environment_python",
        lambda target: pathlib.Path("python") if target == ready else None,
    )
    calls = []

    def prepare(command, **_kwargs):
        calls.append(command)
        return _FakeResult(returncode=0)

    monkeypatch.setattr(_plugin_warmup.common, "run_subprocess", prepare)
    prepared = _plugin_warmup.prepare_targets(lambda: paths, tag="test")
    assert not prepared.failures
    assert [command[-1] for command in prepared.commands] == list(map(str, paths))
    assert [command[-2:] for command in calls] == [["--prepare", str(paths[-1])]]


def test_async_command_preserves_output_and_failure_diagnostic(caplog):
    """非同期コマンドの出力は対象順に報告でき、両ストリームを失わない。"""
    command = [sys.executable, "-c", "import sys; print('output'); print('failure', file=sys.stderr); sys.exit(7)"]
    outcome = asyncio.run(_plugin_warmup.check_command(command))
    assert not outcome.ok
    assert outcome.result is not None and outcome.result.returncode == 7
    assert "output" in outcome.result.stdout and "failure" in outcome.result.stderr
    assert not outcome.report(target="root-1", tag="test")
    assert "root-1" in caplog.text and "failure" in caplog.text and "output" in caplog.text


@pytest.mark.parametrize("cancel", [False, True])
def test_async_command_timeout_or_cancellation_reclaims_child_tree(tmp_path, monkeypatch, cancel):
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "parent.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', {late_descendant.held_source(tmp_path / 'nested.release')!r}])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "print('deadline diagnostic', file=sys.stderr, flush=True)\n"
        "child.wait(timeout=120)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(_plugin_warmup, "_WARMUP_TIMEOUT", 1.0)

    async def check():
        task = asyncio.create_task(_plugin_warmup.check_command([sys.executable, str(script)]))
        if cancel:
            async with asyncio.timeout(5):
                while not pid_file.exists():
                    await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            outcome = await task
            assert not outcome.ok and "TimeoutError" in outcome.error
            assert "deadline diagnostic" in outcome.error

    asyncio.run(check())
    pid = int(pid_file.read_text())
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)


@pytest.mark.parametrize(
    "response,expected",
    [
        ("{", "json"),
        ('{"installed": []}', "uninstalled"),
        ('{"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "enabled": false, "version": "1.2.3"}]}', "disabled"),
        ('{"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "enabled": true, "version": "1.2.3"}]}', "missing"),
        ('{"installed": "invalid"}', "schema"),
        ('{"installed": [{"pluginId": "agent-toolkit@ak110-dotfiles", "enabled": true, "version": "../bad"}]}', "version"),
    ],
)
def test_codex_candidate_diagnostic_preserves_recovery_context(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    response: str,
    expected: str,
) -> None:
    """一覧解析失敗・欠損・正常な対象なしを区別し、原因側の回復を案内する。"""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(_common, "resolve_executable", lambda *_args, **_kwargs: pathlib.Path("/host/codex"))
    monkeypatch.setattr(_common, "run_subprocess", lambda *_args, **_kwargs: _FakeResult(stdout=response))
    with caplog.at_level(logging.INFO):
        target = _plugin_warmup.codex_plugin_script(
            plugin_id="agent-toolkit@ak110-dotfiles",
            plugin_name="agent-toolkit",
            relative_path=pathlib.Path("agent_toolkit/entry.py"),
            tag="warmup",
        )
    if expected == "json":
        assert target is None
        assert "JSON解析に失敗" in caplog.text
        assert str(pathlib.Path("/host/codex")) in caplog.text
        assert "ak110-dotfiles" in caplog.text
        assert "終了状態: 0" in caplog.text
        assert "修復してから" in caplog.text
    elif expected == "missing":
        assert target is not None
        assert "有効版=1.2.3" in caplog.text
        assert f"期待相対パス={pathlib.Path('agent_toolkit/entry.py')}" in caplog.text
        assert "配布物を回復してから" in caplog.text
    elif expected in {"schema", "version"}:
        assert target is None
        assert "修復してから" in caplog.text
        assert any(record.levelno >= logging.WARNING for record in caplog.records)
    else:
        assert target is None
        assert not any(record.levelno >= logging.WARNING for record in caplog.records)


def test_prepare_targets_skips_legacy_root_without_lock_and_prepares_others(tmp_path, monkeypatch, caplog):
    legacy = _target(tmp_path / "legacy")
    current = _target(tmp_path / "current")
    legacy_root = legacy.parents[1]
    (legacy_root / "scripts" / "launch.py.lock").unlink()
    (legacy_root / "pyproject.toml").write_text('[project]\nname = "agent-toolkit"\n', encoding="utf-8")
    (legacy_root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    paths = [legacy, current]
    monkeypatch.setattr(_plugin_warmup, "_resolve_uv", lambda: pathlib.Path("uv"))
    monkeypatch.setattr(_plugin_warmup, "_find_python", lambda _uv: pathlib.Path(sys.executable))
    calls = []

    def prepare(command, **_kwargs):
        calls.append(command)
        return _FakeResult(returncode=0)

    monkeypatch.setattr(_plugin_warmup.common, "run_subprocess", prepare)
    with caplog.at_level(logging.WARNING):
        prepared = _plugin_warmup.prepare_targets(lambda: paths, tag="test")
    assert [command[-1] for command in prepared.commands] == [str(current)]
    assert prepared.legacy == (legacy,)
    assert not prepared.failures
    assert [command[-1] for command in calls] == [str(current)]
    assert "旧形式の配布root" in caplog.text
