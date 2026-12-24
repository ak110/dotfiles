"""CI workflowの主題別契約を検証する。"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from _test_helpers import (
    _JUNIT_UPLOAD,
    _OWNS,
    _RESULT_RUNS,
    REPO_ROOT,
    _run_git,
    _statusline_job,
    expanded_workflow_steps,
    owner_container_value,
    workflow_jobs,
    workflow_mapping,
    workflow_steps,
)
from _test_helpers import (
    _workflow_fixture as _workflow_data_fixture,  # noqa: F401  # pytestがfixtureとして収集する。
)


def _create_statusline_repository(tmp_path: Path, *, statusline_changed: bool) -> tuple[Path, str]:
    origin = tmp_path / "origin"
    origin.mkdir()
    _run_git(origin, "init", "--initial-branch=master")
    _run_git(origin, "config", "user.email", "ci@example.com")
    _run_git(origin, "config", "user.name", "CI")

    manifest = origin / "rust" / "claude-statusline" / "Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('[package]\nname = "claude-statusline"\nversion = "1.0.0"\n', encoding="utf-8")
    (origin / "unrelated.txt").write_text("master\n", encoding="utf-8")
    _run_git(origin, "add", ".")
    _run_git(origin, "commit", "-m", "initial")
    _run_git(origin, "switch", "-c", "develop")

    target = manifest if statusline_changed else origin / "unrelated.txt"
    addition = "# develop\n" if statusline_changed else "develop\n"
    target.write_text(target.read_text(encoding="utf-8") + addition, encoding="utf-8")
    _run_git(origin, "add", ".")
    _run_git(origin, "commit", "-m", "develop change")

    checkout = tmp_path / "checkout"
    _run_git(tmp_path, "clone", "--branch", "develop", origin.as_uri(), str(checkout))
    return checkout, _run_git(checkout, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("statusline_changed", "expected_returncode", "expected_output"),
    [
        (False, 0, "statuslineの変更がないため、バージョン検査を省略する。"),
        (True, 1, "statuslineの変更にはCargo.tomlのバージョン更新が必要である。"),
    ],
)
def test_statusline_version_develop_push_reaches_version_check(
    workflow_data: dict[str, object],
    tmp_path: Path,
    *,
    statusline_changed: bool,
    expected_returncode: int,
    expected_output: str,
) -> None:
    checkout, current_sha = _create_statusline_repository(tmp_path, statusline_changed=statusline_changed)

    for source in (
        "scripts/check_statusline_version.py",
        "scripts/check_rejection.py",
        "agent-toolkit/agent_toolkit/_common/rejection.py",
    ):
        target = checkout / source
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO_ROOT / source).read_bytes())
    step = next(
        step
        for step in expanded_workflow_steps(_statusline_job(workflow_data))
        if step.get("name") == "statuslineのバージョンとタグを検査"
    )
    script = step["run"]
    assert isinstance(script, str)

    result = subprocess.run(
        ["bash"],
        cwd=checkout,
        env={
            "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
            "BASE_SHA": "",
            "CURRENT_SHA": current_sha,
        },
        input=script,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == expected_returncode
    assert expected_output in result.stdout + result.stderr


@pytest.mark.parametrize(
    "job_name,dependencies",
    [
        ("pytest-toolkit-result", ["pytest-toolkit"]),
        ("python-lint-result", ["python-lint"]),
        ("browser-e2e-result", ["browser-e2e-shards"]),
    ],
)
def test_required_results_use_needs(workflow_data: dict[str, object], job_name: str, dependencies: list[str]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)[job_name])
    assert job["needs"] == ["common-ci-owner", *dependencies]
    assert job["if"] == f"${{{{ !cancelled() && {_RESULT_RUNS} }}}}"
    step = workflow_steps(job)[-1]
    assert workflow_mapping(step["env"]) == {
        "OWNS": "${{ needs.common-ci-owner.outputs.owns }}",
        "OWNER_REASON": "${{ needs.common-ci-owner.outputs.reason }}",
        "NEEDS": "${{ toJSON(needs) }}",
    }
    assert step["run"] == "python3 scripts/ci_result.py"


@pytest.mark.parametrize("name", ["ci.yaml", "audit.yaml", "release-statusline.yaml"])
def test_every_job_fails_on_unintended_slowdown(name: str) -> None:
    text = (REPO_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    jobs = workflow_jobs(workflow_mapping(yaml.load(text, Loader=yaml.BaseLoader)))
    for job_name, job in jobs.items():
        minutes = str(workflow_mapping(job).get("timeout-minutes", ""))
        assert minutes.isdecimal() and 0 < int(minutes) < 360, job_name


@pytest.mark.parametrize("path", sorted((REPO_ROOT / ".github" / "workflows").glob("*.yaml")), ids=lambda path: path.name)
def test_every_job_limits_token_permissions(path: Path) -> None:
    """リポジトリの既定（書き込み）の`GITHUB_TOKEN`をjobへ渡さない。  pyfltr: allow-comment"""
    workflow = workflow_mapping(yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
    if "permissions" in workflow:
        return
    for job_name, job in workflow_jobs(workflow).items():
        assert "permissions" in workflow_mapping(job), job_name


def test_diagnostic_logs_are_saved_when_job_times_out() -> None:
    saving = []
    for action in sorted((REPO_ROOT / ".github" / "actions").glob("*/action.yml")):
        runs = workflow_mapping(workflow_mapping(yaml.load(action.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))["runs"])
        for step in workflow_steps(runs):
            if str(step.get("uses", "")).endswith("/upload-diagnostic-logs"):
                saving.append(action.parent.name)
                expected = "${{ always() }}" if action.parent.name == "ci-test-linux" else "${{ failure() || cancelled() }}"
                assert step.get("if") == expected, action
    assert "ci-update-dotfiles-upgrade-windows" in saving
    assert "ci-test-linux" in saving


def test_diagnostic_log_uploads_stay_on_one_drive() -> None:
    """診断ログの各保存stepは1つの保存元だけを対象にし、更新検証homeはrunner.temp配下を探す。

    upload-artifactは1回の保存でWindowsのhome（C:）とrunner.temp（D:）をまたぐと共通の親を求められず失敗し、
    失敗したjobのログを1件も残さない。更新検証は検証rootをrunner.tempへ置くため、保存先もそこへそろえる。
    """
    action = REPO_ROOT / ".github" / "actions" / "upload-diagnostic-logs" / "action.yml"
    runs = workflow_mapping(workflow_mapping(yaml.load(action.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))["runs"])
    staging_condition = "always()"
    steps = workflow_steps(runs)
    (collection_index,) = (index for index, step in enumerate(steps) if step.get("shell") == "pwsh")
    collection = steps[collection_index]
    assert collection["if"] == staging_condition
    staged_paths = []
    for index, step in enumerate(steps):
        if not str(step.get("uses", "")).startswith("actions/upload-artifact@"):
            continue
        patterns = [line.strip() for line in str(workflow_mapping(step["with"])["path"]).splitlines() if line.strip()]
        roots = {pattern.split("/", 1)[0] for pattern in patterns}
        assert len(roots) == 1, patterns
        assert not any("update-dotfiles-upgrade-" in pattern for pattern in patterns), patterns
        if step.get("if") == staging_condition:
            assert collection_index < index
            staged_paths.extend(patterns)
    assert staged_paths == ["${{ runner.temp }}/upgrade-diagnostics/"]
    staging_dir = staged_paths[0].removeprefix("${{ runner.temp }}/").rstrip("/")
    assert f"$destination = Join-Path $env:RUNNER_TEMP '{staging_dir}'" in str(collection["run"])


def test_required_check_display_names(workflow_data: dict[str, object]) -> None:
    jobs = workflow_jobs(workflow_data)
    for key, display in {
        "test-linux": "test-linux",
        "test-windows-result": "test-windows",
        "python-lint-result": "python-lint (3.15)",
        "pytest-root-result": "pytest (3.15)",
        "pytest-toolkit-result": "pytest-toolkit (3.15)",
        "rust-lint": "rust-lint",
        "browser-e2e-result": "browser-e2e",
        "update-dotfiles-upgrade-windows": "update-dotfiles-upgrade (windows)",
    }.items():
        assert workflow_mapping(jobs[key])["name"] == (
            f"${{{{ needs.common-ci-owner.outputs.owns == 'false' && '{display} (non-owner)' || '{display}'" + " }}"
        )
    assert workflow_mapping(jobs["statusline-version"])["name"] == "statusline-version"


def _makefile_variable(name: str) -> str:
    text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(name)} := (.+)$", text, flags=re.MULTILINE)
    assert match is not None, name
    return match.group(1).strip()


def test_ci_deps_check_matches_ci_container(workflow_data: dict[str, object]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["python-lint"])
    assert _makefile_variable("CI_CONTAINER_IMAGE") == owner_container_value(job, "image")

    install = next(step for step in expanded_workflow_steps(job) if step.get("name") == "ネイティブ依存インストール")
    install_lines = [line.strip() for line in str(install["run"]).splitlines() if "apt-get install" in line]
    assert len(install_lines) == 1
    packages = install_lines[0].split("--no-install-recommends", 1)[1].split()
    assert _makefile_variable("CI_NATIVE_PACKAGES").split() == packages

    versions = {
        str(workflow_mapping(workflow_mapping(value)["env"])["UV_PYTHON"])
        for name, value in workflow_jobs(workflow_data).items()
        if name in {"python-lint", "pytest-root", "pytest-toolkit"}
    }
    assert set(_makefile_variable("CI_PYTHON_VERSIONS").split()) == versions


def test_update_checks_container_dependencies_after_lock_updates() -> None:
    text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    match = re.search(r"^update:[^\n]*\n((?:\t.*\n)+)", text, flags=re.MULTILINE)
    assert match is not None
    commands = match.group(1).splitlines()
    check = commands.index("\t$(MAKE) ci-deps-check")
    assert next(index for index, command in enumerate(commands) if "uv sync --upgrade" in command) < check
    assert (
        next(
            index
            for index, command in enumerate(commands)
            if "uv lock --upgrade --script agent-toolkit/scripts/launch.py" in command
        )
        < check
    )
    assert "\t$(MAKE) test" not in commands


@pytest.mark.parametrize("scope", ["直下", "toolkit"])
def test_pytest_runs_once_and_saves_results(workflow_data: dict[str, object], scope: str) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["pytest-root" if scope == "直下" else "pytest-toolkit"])
    steps = expanded_workflow_steps(job)
    names = [step.get("name") for step in steps]
    pytest_name = f"Python 3.15 pytest {scope}"
    pytest_index = names.index(pytest_name)
    assert names.count(pytest_name) == 1
    pytest_step = steps[pytest_index]
    assert str(pytest_step["if"]).startswith(_OWNS)

    # 全ケースの合否と個別所要を、pytestの成否によらず各jobの同じ結果としてartifactへ保存する。
    command = str(pytest_step["run"])
    assert command.startswith("set -euo pipefail\n")
    assert 'echo "junit=$junit"' in command and '>> "$GITHUB_OUTPUT"' in command
    assert command.index('echo "junit=$junit"') < command.index("--junitxml=")
    assert '--junitxml="$junit"' in command
    # 作業ブランチへのpushだけが影響選択（scripts/ci_pytest_impact.sh）で実行する。  pyfltr: allow-comment
    assert '--test-shard="$TEST_SHARD"' in command
    assert 'exec bash scripts/ci_pytest_impact.sh "$junit" "$TEST_SHARD"' in command
    assert pytest_step["id"] == "pytest"
    annotate, upload = steps[pytest_index + 1 : pytest_index + 3]
    assert "scripts/ci_annotations.py" in str(annotate["run"])
    assert str(upload["uses"]).startswith("actions/upload-artifact@")
    assert upload["if"] == _JUNIT_UPLOAD
    assert "continue-on-error" not in pytest_step and "continue-on-error" not in upload
    settings = workflow_mapping(upload["with"])
    assert settings["path"] == "${{ steps.pytest.outputs.junit }}"
    assert settings["if-no-files-found"] == "error"
    if scope == "直下":
        assert 'junit="$RUNNER_TEMP/pytest-root-junit-$shard.xml"' in command
        assert settings["name"] == "${{ steps.pytest.outputs.artifact }}"
    else:
        assert "--maxfail=0" in command

        assert 'shard="${TEST_SHARD%%/*}-of-${TEST_SHARD##*/}"' in command
        assert 'junit="$RUNNER_TEMP/pytest-toolkit-junit-$shard.xml"' in command
        assert 'echo "artifact=pytest-toolkit-junit-$shard"' in command
        assert settings["name"] == "${{ steps.pytest.outputs.artifact }}"


def test_root_pytest_uses_job_local_memory_for_dependencies(workflow_data: dict[str, object]) -> None:
    root = workflow_mapping(workflow_jobs(workflow_data)["pytest-root"])
    mount = owner_container_value(root, "options")
    assert "--tmpfs /opt/pytest-env:exec,size=3g" in mount
    steps = workflow_steps(root)
    link = next(i for i, step in enumerate(steps) if step.get("run") == "ln -s /opt/pytest-env .venv")
    sync = next(i for i, step in enumerate(steps) if step.get("uses") == "./.github/actions/prepare-python-check")
    assert link < sync
    assert steps[link]["if"] == steps[sync]["if"]


def test_root_pytest_result_depends_on_all_shards(workflow_data: dict[str, object]) -> None:
    jobs = workflow_jobs(workflow_data)
    root = workflow_mapping(jobs["pytest-root"])
    result = workflow_mapping(jobs["pytest-root-result"])
    strategy = workflow_mapping(root["strategy"])
    assert strategy["fail-fast"] == "false"
    assert workflow_mapping(strategy["matrix"])["shard"] == ["1/2", "2/2"]
    assert result["needs"] == ["common-ci-owner", "pytest-root"]
    assert result["if"] == f"${{{{ !cancelled() && {_RESULT_RUNS} }}}}"
    assert workflow_steps(result)[-1]["run"] == "python3 scripts/ci_result.py"


def test_pytest_impact_fetches_merged_artifacts_without_actions_cache(workflow_data: dict[str, object]) -> None:
    jobs = workflow_jobs(workflow_data)
    for job_name in ("pytest-root", "pytest-toolkit"):
        job = workflow_mapping(jobs[job_name])
        permissions = workflow_mapping(job["permissions"])
        assert permissions.get("actions") == "read"
        steps = workflow_steps(job)
        fetch = next(step for step in steps if step.get("id") == "impact-history")
        assert fetch.get("run") == f"python3 scripts/ci_pytest_fetch.py {job_name}"
        assert "uses" not in fetch
        assert not any(str(step.get("uses", "")).startswith("actions/cache/") for step in steps)


def test_browser_e2e_allows_slow_setup_and_cleanup(workflow_data: dict[str, object]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["browser-e2e-shards"])
    # 49054378480の準備・依存導入・72%時点からの推計に、成果物の保存と終了処理を加える。 pyfltr: allow-comment
    run = next(step for step in workflow_steps(job) if step.get("uses") == "./.github/actions/ci-browser-e2e")
    run_seconds = int(str(run["timeout-minutes"])) * 60
    assert 120 + 475 / 0.72 + 7 <= run_seconds <= 16 * 60
    assert int(str(job["timeout-minutes"])) * 60 >= 365 + 120 + 475 / 0.72 + 7


def test_browser_e2e_preserves_junit_cpu_data_without_changing_test_result(workflow_data: dict[str, object]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["browser-e2e-shards"])
    assert job["strategy"] == {"fail-fast": "false", "matrix": {"shard": ["1/3", "2/3", "3/3"]}}
    steps = expanded_workflow_steps(job)
    e2e = next(step for step in steps if step.get("uses") == "./.github/actions/ci-browser-e2e")
    assert e2e["if"] == "steps.selection.outputs.selected == 'true'"
    assert e2e["with"] == {"shard": "${{ matrix.shard }}"}
    names = [step.get("name") for step in steps]
    pytest_index = names.index("ブラウザーE2E")
    pytest_step, failure, upload = steps[pytest_index : pytest_index + 3]
    assert pytest_step["id"] == "pytest"
    assert pytest_step["env"] == {"TEST_SHARD": "${{ inputs.shard }}", "PYTEST_REPORT_FAILURES_IMMEDIATELY": "1"}
    assert "continue-on-error" not in pytest_step
    command = str(pytest_step["run"])
    assert 'shard="${TEST_SHARD%%/*}-of-${TEST_SHARD##*/}"' in command
    assert 'artifact="browser-e2e-junit-$shard"' in command
    assert 'junit="$RUNNER_TEMP/$artifact.xml"' in command
    assert '>> "$GITHUB_OUTPUT"' in command
    assert command.index('>> "$GITHUB_OUTPUT"') < command.index("--junitxml=")
    assert "-p agent_toolkit._testing.pytest_plugin" in command
    assert command.strip().endswith('--junitxml="$junit" --test-shard="$TEST_SHARD"')
    assert failure["if"] == "${{ failure() }}"
    assert failure["id"] == "evidence"
    assert "continue-on-error" not in failure
    assert workflow_mapping(failure["with"]) == {
        "name": "browser-failure-${{ github.job }}-${{ strategy.job-index }}",
        "path": "${{ runner.temp }}/browser-failure-*",
        "if-no-files-found": "ignore",
    }
    assert upload["uses"] == failure["uses"]
    assert str(upload["uses"]).startswith("actions/upload-artifact@")
    assert " ".join(str(upload["if"]).split()) == (
        "${{ !cancelled() && steps.pytest.outputs.junit != '' && "
        "(steps.pytest.outcome == 'success' || steps.pytest.outcome == 'failure') }}"
    )
    assert upload["continue-on-error"] == "true"
    assert workflow_mapping(upload["with"]) == {
        "name": "${{ steps.pytest.outputs.artifact }}",
        "path": "${{ steps.pytest.outputs.junit }}",
        "if-no-files-found": "ignore",
    }
    summary = steps[pytest_index + 3]
    assert summary["continue-on-error"] == "true"
    assert summary["if"] == "${{ !cancelled() }}"
    values = workflow_mapping(summary["env"])
    assert values["DEPENDENCY_STATUS"] == "${{ steps.dependencies.outcome }}"
    assert values["CHROMIUM_STATUS"] == "${{ steps.chromium.outcome }}"
    assert values["JUNIT_ID"] == "${{ steps.junit.outputs.artifact-id }}"
    assert values["EVIDENCE_ID"] == "${{ steps.evidence.outputs.artifact-id }}"
    assert "試験の開始前に失敗" in str(summary["run"])
    assert '>> "$GITHUB_STEP_SUMMARY"' in str(summary["run"])


def test_linux_runs_install_even_when_upgrade_fails(workflow_data: dict[str, object]) -> None:
    """1つのjobで順に実行しても、更新の失敗や時間切れで新規導入の結果を失わない。  pyfltr: allow-comment"""
    job = workflow_mapping(workflow_jobs(workflow_data)["test-linux"])
    assert job["needs"] == "common-ci-owner"
    _, checkout, action = workflow_steps(job)
    assert checkout["if"] == action["if"] == _OWNS
    assert "ref" not in workflow_mapping(checkout["with"])
    steps = expanded_workflow_steps(job)
    names = [str(step.get("name", "")) for step in steps]
    placement, upgrade, install, verify, lint, vm_tests = (
        names.index(name)
        for name in (
            "検証の準備",
            "旧版からの更新と結果確認",
            "install.sh 実行",
            "主要ファイルの存在確認",
            "PowerShellスクリプトの静的検査",
            "コンテナーで動かせない試験",
        )
    )
    assert placement < upgrade < install < verify < lint < vm_tests
    assert 'echo "TMPDIR=$RUNNER_TEMP" >> "$GITHUB_ENV"' in str(steps[placement]["run"])
    assert "continue-on-error" not in steps[upgrade]
    assert steps[install]["id"] == "install"
    assert steps[install]["if"] == steps[lint]["if"] == "${{ !cancelled() && steps.prepared.outcome == 'success' }}"
    assert steps[verify]["if"] == "${{ !cancelled() && steps.install.outcome == 'success' }}"
    limits = [str(steps[index]["run"]) for index in (upgrade, install, verify)]
    assert ["ci_linux_phase.sh upgrade 6m" in limits[0], "ci_linux_phase.sh install 2m" in limits[1]] == [True, True]
    assert "ci_linux_phase.sh verify-install 45s" in limits[2]
    assert "ci_linux_phase.sh powershell-lint 2m bash scripts/ci_powershell_lint.sh" in str(steps[lint]["run"])
    assert steps[vm_tests]["if"] == "${{ !cancelled() && steps.prepared.outcome == 'success' }}"
    assert "ci_linux_phase.sh vm-tests 5m" in str(steps[vm_tests]["run"])
    assert int(str(job["timeout-minutes"])) * 60 >= 6 * 60 + 2 * 60 + 45 + 2 * 60 + 5 * 60 + 120


def test_skipped_tests_compares_every_job_that_runs_all_tests(workflow_data: dict[str, object]) -> None:
    """`skip`の照合が、全件を実行するrunで、JUnit XMLを出す全jobの成果物を受け取る。  pyfltr: allow-comment"""
    jobs = workflow_jobs(workflow_data)
    job = workflow_mapping(jobs["skip-check"])
    assert job["needs"] == ["common-ci-owner", "test-linux", "test-windows-tests", "pytest-root", "pytest-toolkit"]
    # 影響する試験だけを選ぶrunでは飛ばすので、マージ用の候補の確認が試験の未実行とみなす名前にしない。  # pyfltr: allow-comment
    assert "test" not in str(job["name"])
    assert job["if"] == f"{_OWNS} && needs.common-ci-owner.outputs.pytest_impact == 'false'"
    vm_steps = expanded_workflow_steps(workflow_mapping(jobs["test-linux"]))
    command = next(str(step["run"]) for step in vm_steps if step.get("id") == "vm-tests")
    assert "pytest -v -m linux_vm --maxfail=0" in command
    names = [
        str(workflow_mapping(step["with"])["name"])
        for step in vm_steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    download = str(workflow_steps(job)[-1]["run"])
    assert "linux-vm-junit" in names
    assert "--pattern 'pytest-*-junit-*' --pattern linux-vm-junit" in download


@pytest.mark.parametrize(
    ("job_name", "previous", "condition", "settings"),
    [
        (
            "rust-lint",
            "./.github/actions/ci-rust-lint",
            "steps.selection.outputs.selected == 'true'",
            {"target": "x86_64-unknown-linux-musl", "binary": "atk-launcher"},
        ),
        (
            "test-windows-codex",
            "./dotfiles/.github/actions/ci-codex-windows",
            "needs.common-ci-owner.outputs.rust == 'true'",
            {"source": "dotfiles", "target": "x86_64-pc-windows-msvc", "binary": "atk-launcher.exe"},
        ),
    ],
)
def test_launcher_checks_run_after_a_failure_without_publishing_rights(
    workflow_data: dict[str, object], job_name: str, previous: str, condition: str, settings: dict[str, str]
) -> None:
    """まとめたjobでも、先の検査の失敗と区別して結果を出し、来歴を発行する権限を持たない。  pyfltr: allow-comment"""
    job = workflow_mapping(workflow_jobs(workflow_data)[job_name])
    before, launcher = [step for step in workflow_steps(job) if str(step.get("uses", "")).startswith("./")][-2:]
    assert before["uses"] == previous
    assert launcher["name"] == "atk-launcherの検証"
    assert str(launcher["uses"]).endswith("/.github/actions/ci-atk-launcher")
    assert launcher["if"] == f"${{{{ !cancelled() && {condition} }}}}"
    assert workflow_mapping(launcher["with"]) == settings
    assert "permissions" not in job
    build = next(step for step in expanded_workflow_steps(job) if step.get("name") == "atk-launcherのビルドと試験")
    for command in ("cargo fmt --check", "cargo clippy --locked", "cargo test --locked", "cargo build --release --locked"):
        assert command in str(build["run"])


def test_common_jobs_fit_in_the_parallel_job_limit(workflow_data: dict[str, object]) -> None:
    """候補とdevelopのrunのjobが、同時に動く20ジョブの枠に1つのrunで収まる。  pyfltr: allow-comment"""
    count = 0
    for name, value in workflow_jobs(workflow_data).items():
        job = workflow_mapping(value)
        # 版・集約のjobは候補とdevelopでは動かず、配布物のjobは同じソースのReleaseが無い時だけ動く。  pyfltr: allow-comment
        # interleavingはcommon-ci-ownerの、skip-checkは試験の各jobの終了後に、入れ替わりで動く。  pyfltr: allow-comment
        if name in {"interleaving", "skip-check"} or name.endswith(("-result", "-build", "-version")):
            continue
        matrix = workflow_mapping(workflow_mapping(job.get("strategy", {})).get("matrix", {}))
        shards = matrix.get("shard", [""])
        assert isinstance(shards, list)
        count += len(shards)
    assert count < 20


def test_removal_registry_expiry_runs_only_in_scheduled_audit() -> None:
    """撤去表の期限は定期実行のAuditだけで判定し、push・PR毎のCIでは判定しない。

    期限の判定は実行日で結果が変わるため、無関係な変更のCIとcommit hookを日付で止めないようにする。
    """
    audit = yaml.safe_load((REPO_ROOT / ".github/workflows/audit.yaml").read_text(encoding="utf-8"))
    command = "uv run --frozen python -m pytools._internal.removal_registry_report"
    steps = audit["jobs"]["removal-registry"]["steps"]
    assert any(step.get("run") == command for step in steps)
    assert set(audit[True]) == {"schedule", "workflow_dispatch"}
    ci_text = (REPO_ROOT / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
    assert "removal_registry_report" not in ci_text


def test_interleaving_mutants_run_only_in_scheduled_audit() -> None:
    """網羅検査へ変異を当てる確認は定期実行のAuditだけで行い、通常のCIの結果を変えない。  pyfltr: allow-comment"""
    audit = yaml.safe_load((REPO_ROOT / ".github/workflows/audit.yaml").read_text(encoding="utf-8"))
    steps = audit["jobs"]["interleaving-mutants"]["steps"]
    assert any(step.get("run") == "uv run --frozen python scripts/run_interleaving_mutants.py" for step in steps)
    ci_text = (REPO_ROOT / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
    assert "run_interleaving_mutants" not in ci_text
    assert "_INTERLEAVINGS_MUTANT" not in ci_text


@pytest.mark.skipif(os.name == "nt", reason="Linux Audit jobのbashで検証する")
@pytest.mark.parametrize(
    ("report", "audit_rc", "expected_rc", "message"),
    [
        ('{"vulnerabilities":{"found":false,"count":0,"list":[]}}', 0, 0, "Rust監査完了"),
        ('{"vulnerabilities":{"found":true,"count":1,"list":[]}}', 1, 1, "既知の脆弱性があります"),
        ('{"vulnerabilities":{"found":false,"count":0,"list":[]}}', 2, 2, "異常終了"),
        ("", 2, 1, "結果を取得できません"),
    ],
)
def test_rust_audit_distinguishes_findings_and_tool_failure(
    tmp_path: Path, report: str, audit_rc: int, expected_rc: int, message: str
) -> None:
    audit = yaml.safe_load((REPO_ROOT / ".github/workflows/audit.yaml").read_text(encoding="utf-8"))

    steps = audit["jobs"]["rust-audit"]["steps"]
    script = next(step["run"] for step in steps if step.get("name") == "Rust依存の監査")
    binary = tmp_path / "bin"
    binary.mkdir()
    mise = binary / "mise"
    mise.write_text('#!/bin/sh\nprintf "%s" "$AUDIT_REPORT"\nexit "$AUDIT_RC"\n', encoding="utf-8")
    mise.chmod(0o755)
    source = tmp_path / "audit.sh"
    source.write_text(script, encoding="utf-8")
    environment = dict(os.environ)
    environment.update(
        PATH=str(binary) + os.pathsep + environment["PATH"],
        RUNNER_TEMP=str(tmp_path),
        AUDIT_REPORT=report,
        AUDIT_RC=str(audit_rc),
    )
    result = subprocess.run(
        ["bash", str(source)], env=environment, capture_output=True, text=True, encoding="utf-8", check=False
    )
    assert result.returncode == expected_rc, result.stdout + result.stderr
    assert message in result.stdout
    if report:
        assert report in result.stdout
