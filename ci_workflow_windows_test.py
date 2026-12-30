import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from agent_toolkit import perf_regression_test

from _test_helpers import (
    REPO_ROOT,
    expanded_workflow_steps,
    workflow_jobs,
    workflow_mapping,
    workflow_step_source,
)
from _test_helpers import (
    _workflow_fixture as _workflow_data_fixture,  # noqa: F401  # pytestがフィクスチャとして収集する。
)


def _windows_step(steps: list[dict[str, object]], name: str) -> tuple[int, dict[str, object]]:
    matches = [(i, step) for i, step in enumerate(steps) if step.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


_MOZILLA_STEP = "Mozilla予約タスクの停止"


def test_windows_mozilla_tasks_are_stopped_before_upgrade_check(workflow_data: dict[str, object]) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["update-dotfiles-upgrade-windows"]))
    stop_index, stop_step = _windows_step(steps, _MOZILLA_STEP)
    check_index, check_step = _windows_step(steps, "直前の公開コミットからの update-dotfiles 更新検証")
    assert stop_index < check_index
    assert stop_step.get("if") == check_step.get("if")
    assert stop_step.get("shell") == "pwsh"


def test_windows_upgrade_check_places_verification_root_on_runner_disk(workflow_data: dict[str, object]) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["update-dotfiles-upgrade-windows"]))
    _, check_step = _windows_step(steps, "直前の公開コミットからの update-dotfiles 更新検証")
    lines = [line.strip() for line in str(check_step["run"]).splitlines()]
    check = next(index for index, line in enumerate(lines) if "scripts/check_update_dotfiles_upgrade.py" in line)
    assert '--windows-ci "$env:GITHUB_EVENT_NAME" "$env:GITHUB_REF_NAME"' in lines[check]
    for variable in ("TEMP", "TMP"):
        assert f"$env:{variable} = $env:RUNNER_TEMP" in lines[:check], variable


def test_windows_tests_place_basetemp_on_runner_disk(workflow_data: dict[str, object]) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-tests"]))
    _, step = _windows_step(steps, "Windows境界テスト")
    assert '--basetemp="$env:RUNNER_TEMP/pytest-windows"' in str(step["run"])


@pytest.mark.parametrize(
    ("junit", "measured"),
    [
        ('<testcase classname="agent_toolkit.perf_regression_test" name="{name}[atk_wi_list]" time="1.0" />', True),
        ('<testcase classname="other_test" name="test_other" time="1.0" />', False),
        (None, False),
    ],
    ids=["measured", "other-tests", "no-junit"],
)
def test_windows_shard_that_measures_performance_requires_its_record(
    workflow_data: dict[str, object], tmp_path: Path, junit: str | None, *, measured: bool
) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-tests"]))
    _, probe = _windows_step(steps, "性能回帰を測定した分割かを確認")
    _, upload = _windows_step(steps, "性能回帰の測定記録を保存")
    assert probe["id"] == "perf" and probe["if"] == "always()"
    assert upload["if"] == "${{ always() && steps.perf.outputs.measured == 'true' }}"
    assert workflow_mapping(upload["with"])["if-no-files-found"] == "error"

    test = perf_regression_test.test_entry_work_matches_its_scale
    assert "windows" in {mark.name for mark in getattr(test, "pytestmark", [])}
    path, output = tmp_path / "junit.xml", tmp_path / "output"
    if junit is not None:
        path.write_text(junit.format(name=test.__name__), encoding="utf-8")
    result = subprocess.run(
        ["bash", "-e", "-c", str(probe["run"])],
        env={**os.environ, "JUNIT": str(path), "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert output.exists() == measured


def test_install_jobs_keep_uv_cache_on_the_work_disk_without_github_cache(workflow_data: dict[str, object]) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-tests"]))
    settings = workflow_mapping(next(step for step in steps if "setup-uv@" in str(step.get("uses", "")))["with"])
    assert settings["enable-cache"] == "false" and "save-cache" not in settings
    assert settings["cache-local-path"] == "${{ runner.temp }}/setup-uv-cache"


@pytest.mark.linux_vm
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
@pytest.mark.parametrize("pytest_exit_code", [0, 7])
def test_windows_codex_integration_preserves_final_code(
    workflow_data: dict[str, object],
    tmp_path: Path,
    pytest_exit_code: int,
) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-codex"]))
    script = workflow_step_source(_windows_step(steps, "Windows Codex command integration")[1])
    probe = tmp_path / "integration.ps1"
    probe.write_text(
        "function codex { $global:LASTEXITCODE = 0 }\n"
        f"function uv {{ $global:LASTEXITCODE = {pytest_exit_code} }}\n" + script,
        encoding="utf-8",
    )
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-File", str(probe)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == pytest_exit_code, result.stdout + result.stderr
    assert f"pytest_exit_code={pytest_exit_code}" in result.stdout
    assert "Codex境界pytest開始: at=" in result.stdout
    assert "Codex境界pytest終了: at=" in result.stdout


@pytest.mark.linux_vm
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
@pytest.mark.parametrize("failure", ["none", "npm", "missing-cli", "wrong-version"])
def test_windows_codex_installer_requires_pinned_executable(
    workflow_data: dict[str, object], tmp_path: Path, failure: str
) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-codex"]))
    script = workflow_step_source(_windows_step(steps, "Codex CLI 0.163.0の導入")[1])
    executable = tmp_path / "codex.ps1"
    version = "codex-cli 0.162.0" if failure == "wrong-version" else "codex-cli 0.163.0"
    executable.write_text(f"Write-Output '{version}'\n", encoding="utf-8-sig")
    quoted_cli = str(executable).replace("'", "''")
    quoted_directory = str(tmp_path).replace("'", "''")
    npm_status = 1 if failure == "npm" else 0
    binaries = (
        "@()"
        if failure == "missing-cli"
        else f"[pscustomobject]@{{FullName='{quoted_cli}';DirectoryName='{quoted_directory}'}}"
    )
    prelude = "\n".join(
        (
            f"function npm.cmd {{ $global:LASTEXITCODE = {npm_status}; Write-Output 'npm-test' }}",
            f"function Get-ChildItem {{ {binaries} }}",
        )
    )
    script_path = tmp_path / "install.ps1"
    script_path.write_text(f"{prelude}\n{script}", encoding="utf-8-sig")
    github_path = tmp_path / "github-path"
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", str(script_path)],
        env={**os.environ, "GITHUB_PATH": str(github_path)},
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert (result.returncode == 0) == (failure == "none"), result.stdout + result.stderr
    if failure == "none":
        assert github_path.read_text(encoding="utf-8-sig").strip() == str(tmp_path)
        assert version in result.stdout
    else:
        assert not github_path.exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
@pytest.mark.parametrize(
    ("tasks", "expected_lines", "unexpected"),
    [
        (
            [("\\Mozilla\\", "Firefox Default Browser Agent 308046B0AF4A39CB", "Running"), ("\\Other\\", "Keep", "Ready")],
            [
                "STOP \\Mozilla\\Firefox Default Browser Agent 308046B0AF4A39CB",
                "TaskPath=\\Mozilla\\ TaskName=Firefox Default Browser Agent 308046B0AF4A39CB State=Disabled",
            ],
            "Keep",
        ),
        ([("\\Other\\", "Keep", "Ready")], ["TaskPathが\\Mozilla\\の予約タスクは0件である。"], "Keep"),
    ],
)
def test_windows_mozilla_step_disables_only_mozilla_tasks(
    workflow_data: dict[str, object],
    tmp_path: Path,
    tasks: list[tuple[str, str, str]],
    expected_lines: list[str],
    unexpected: str,
) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["update-dotfiles-upgrade-windows"]))
    script = workflow_step_source(_windows_step(steps, _MOZILLA_STEP)[1])
    assert isinstance(script, str)
    entries = ",".join(
        f"[pscustomobject]@{{TaskPath='{path}';TaskName='{name}';State='{state}'}}" for path, name, state in tasks
    )
    prelude = "\n".join(
        (
            f"function Get-ScheduledTask {{ @({entries}) }}",
            'function Stop-ScheduledTask { param($TaskPath, $TaskName) Write-Output "STOP $TaskPath$TaskName" }',
            "function Disable-ScheduledTask { param($TaskPath, $TaskName) "
            "[pscustomobject]@{TaskPath=$TaskPath;TaskName=$TaskName;State='Disabled'} }",
        )
    )
    script_path = tmp_path / "step.ps1"
    script_path.write_text(f"{prelude}\n{script}", encoding="utf-8-sig")
    pwsh = shutil.which("pwsh")
    assert pwsh is not None

    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", str(script_path)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    for line in expected_lines:
        assert line in lines
    assert unexpected not in result.stdout


@pytest.mark.linux_vm
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
def test_windows_diagnostic_artifact_redacts_home_and_service_logs(
    workflow_data: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-tests"]))
    collection = next(step for step in steps if step.get("shell") == "pwsh" and "ci_copy_diagnostic.py" in str(step.get("run")))
    _, upload = _windows_step(steps, "Windowsの伏字化した診断ログの保存")
    destination = tmp_path / str(workflow_mapping(upload["with"])["path"]).removeprefix("${{ runner.temp }}/")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("RUNNER_OS", "Windows")
    monkeypatch.setenv("GITHUB_ACTION_PATH", str(REPO_ROOT / ".github/actions/upload-diagnostic-logs"))
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    logs = ["install.log", "sync-report.json", "services/agents-server-1/stderr.log.1"]
    for log in logs:
        source = tmp_path / "local/agent-toolkit" / log
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("token=example-install-value", encoding="utf-8")
    result = subprocess.run(["pwsh", "-NoProfile", "-Command", str(collection["run"])], capture_output=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    for log in logs:
        saved = (destination / log).read_text(encoding="utf-8")
        assert "example-install-value" not in saved and "[REDACTED]" in saved


@pytest.mark.linux_vm
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
@pytest.mark.parametrize("generated", [False, True])
def test_windows_failed_pytest_publishes_only_generated_junit(
    workflow_data: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, generated: bool
) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-tests"]))
    _, step = _windows_step(steps, "Windows境界テスト")
    _, upload = _windows_step(steps, "Windows境界テストのJUnit XMLを保存")
    assert upload["if"] == "${{ !cancelled() && steps.pytest.outputs.name != '' }}"
    output = tmp_path / "output"
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("TEST_SHARD", "1/2")
    name = "pytest-windows-junit-1-of-2"
    if generated:
        (tmp_path / f"{name}.xml").touch()
    script = tmp_path / "test.ps1"
    script.write_text("function uv { $global:LASTEXITCODE = 7 }\n" + str(step["run"]), encoding="utf-8")
    result = subprocess.run(["pwsh", "-NoProfile", "-File", script], capture_output=True, check=False)
    assert result.returncode == 7, result.stderr
    if generated:
        assert output.read_text(encoding="utf-8").strip() == f"name={name}"
    else:
        assert not output.exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
def test_windows_install_stops_before_reading_config(
    workflow_data: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-install"]))
    _, step = _windows_step(steps, "install.ps1から初回導入とバックアップを検証")
    for key in ("USERPROFILE", "DOTFILES_DIR", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    (tmp_path / "install.ps1").write_text("exit 27", encoding="utf-8")
    script = tmp_path / "step.ps1"
    script.write_text(str(step["run"]), encoding="utf-8")
    result = subprocess.run(["pwsh", "-NoProfile", "-File", script], capture_output=True, check=False)
    assert result.returncode == 27, result.stderr
