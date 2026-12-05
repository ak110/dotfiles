"""CI workflowの主題別契約を検証する。"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from _test_helpers import (
    _workflow_fixture as _workflow_data_fixture,  # noqa: F401  # pytestがfixtureとして収集する。
)
from _test_helpers import (
    expanded_workflow_steps,
    workflow_jobs,
    workflow_mapping,
    workflow_step_source,
    workflow_steps,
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
    """Windowsの更新検証は、検証rootを作る前に一時領域をrunnerの作業ディスク（runner.temp）へ向ける。

    OSディスクでは小さなファイルの書込みが数倍遅く、uvのキャッシュと別ドライブになってhardlinkできない。
    診断ログの保存はrunner.temp配下の検証homeを探すため、置き場所がずれると失敗時のログも失われる。
    """
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["update-dotfiles-upgrade-windows"]))
    _, check_step = _windows_step(steps, "直前の公開コミットからの update-dotfiles 更新検証")
    lines = [line.strip() for line in str(check_step["run"]).splitlines()]
    check = next(index for index, line in enumerate(lines) if "scripts/check_update_dotfiles_upgrade.py" in line)
    assert '$old = git rev-list --first-parent -1 "--before=@$currentTime" origin/master' in lines[:check]
    assert "--old-ref $old" in lines[check]
    for variable in ("TEMP", "TMP"):
        assert f"$env:{variable} = $env:RUNNER_TEMP" in lines[:check], variable


def test_windows_tests_place_basetemp_on_runner_disk(workflow_data: dict[str, object]) -> None:
    """Windows境界テストは、試験の一時領域をuvのキャッシュと同じrunnerの作業ディスク（runner.temp）へ置く。

    既定の一時領域はOSディスクにあり、実の依存環境を新規に作る試験がuvのキャッシュからhardlinkできずに全量を複製する。
    その書込みが同時に動く他の試験のプロセス起動まで遅らせ、上限切れを起こす。
    """
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-tests"]))
    _, step = _windows_step(steps, "Windows境界テスト")
    # PowerShellは二重引用の中だけ変数を展開する。`shlex.split`は引用の種類を区別しないため、原文で確かめる。
    assert '--basetemp="$env:RUNNER_TEMP/pytest-windows"' in str(step["run"])


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
@pytest.mark.parametrize("pytest_exit_code", [0, 7])
def test_windows_codex_integration_preserves_final_code(
    workflow_data: dict[str, object],
    tmp_path: Path,
    pytest_exit_code: int,
) -> None:
    """実PowerShellがpytest相当の成否を最終ログとstep終了コードの両方へ保持する。"""
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-tests"]))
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


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh未インストール")
@pytest.mark.parametrize("failure", ["none", "npm", "missing-cli", "wrong-version"])
def test_windows_codex_installer_requires_pinned_executable(
    workflow_data: dict[str, object], tmp_path: Path, failure: str
) -> None:
    """導入stepの実PowerShellがnpm失敗・CLI不在・版不一致を非0にし、成功時だけPATHを配送する。"""
    steps = expanded_workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["test-windows-tests"]))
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
    if failure in {"missing-cli", "wrong-version"}:
        assert "npm導入ログ" in result.stdout + result.stderr
        assert "Re-run failed" in result.stdout + result.stderr
        assert "再実行してください" in result.stdout + result.stderr


def test_windows_required_check_waits_for_tests_and_install(workflow_data: dict[str, object]) -> None:
    """必須checkの`test-windows`は境界テストと初回導入の両jobを待ち、両方の成功だけを成功にする。"""
    result = workflow_mapping(workflow_jobs(workflow_data)["test-windows-result"])
    assert result["needs"] == ["common-ci-owner", "test-windows-tests", "test-windows-install"]
    assert result["if"] == "${{ !cancelled() }}"
    step = workflow_steps(result)[-1]
    assert workflow_mapping(step["env"])["NEEDS"] == "${{ toJSON(needs) }}"
    assert step["run"] == "python3 scripts/ci_result.py"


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
    # Windowsの予約タスクcmdletは他のOSに無いため、同名の関数で置き換えて分岐と出力を確かめる。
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
