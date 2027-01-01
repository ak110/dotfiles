import itertools
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from _test_helpers import (
    REPO_ROOT,
    expanded_workflow_steps,
    load_workflow_file,
    workflow_jobs,
    workflow_mapping,
    workflow_steps,
)
from _test_helpers import (
    _workflow_fixture as _workflow_data_fixture,  # noqa: F401  # pytestがフィクスチャとして収集する。
)


def _common_jobs() -> dict[str, dict[str, object]]:
    return {name: workflow_mapping(job) for name, job in workflow_jobs(load_workflow_file("common-checks.yaml")).items()}


def test_checkout_stops_the_first_attempt_and_retries_with_the_same_inputs_after_a_timeout() -> None:
    for path in (REPO_ROOT / ".github/workflows").glob("*.y*ml"):
        for name, raw in workflow_jobs(load_workflow_file(path.name)).items():
            job = workflow_mapping(raw)
            steps = workflow_steps(job)
            checkouts = [i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/checkout@")]
            if not checkouts:
                continue
            assert checkouts == [0, 2, 4], (path, name)
            first, stop1, second, stop2, third = steps[:5]
            assert (first["timeout-minutes"], second["timeout-minutes"], third["timeout-minutes"]) == ("1", "1", "3")
            assert first["continue-on-error"] == "true" and second["continue-on-error"] == "true"
            assert "continue-on-error" not in third
            assert "if" not in first
            assert stop1["if"] == second["if"] == f"steps.{first['id']}.outcome == 'failure'"
            assert stop2["if"] == third["if"] == f"steps.{second['id']}.outcome == 'failure'"
            assert stop1["run"] == stop2["run"]
            assert first["uses"] == second["uses"] == third["uses"]
            assert first.get("with") == second.get("with") == third.get("with")
            assert int(str(job["timeout-minutes"])) >= 7, (path, name)


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="procfsのあるOSだけで動く")
def test_stop_step_ends_only_the_first_checkout_and_its_git(tmp_path: Path) -> None:
    steps = workflow_steps(workflow_mapping(workflow_jobs(load_workflow_file("ci.yaml"))["common-ci-owner"]))
    # 手元のほかのプロセスを止めないよう、対象の名前と同じ形のまま、この試験だけのパスに替える。 pyfltr: allow-comment(判断の理由)
    marker = tmp_path.name
    command = str(steps[1]["run"])
    names = ("/actions/checkout/", "/bin/git", "/git-core/")
    for name in names:
        assert name in command
        command = command.replace(name, f"/{marker}{name}")
    script = tmp_path / "stop.sh"
    script.write_text(command, encoding="utf-8")
    # CIのコンテナーのイメージには外部コマンドの`kill`がない。 pyfltr: allow-comment(外部制約)
    commands = tmp_path / "commands"
    commands.mkdir()
    (commands / "cut").symlink_to(shutil.which("cut") or "cut")
    # 走査中にほかのプロセスが終わると、`grep`は一致を出力しても2で終わる。 pyfltr: allow-comment(外部制約)
    grep = commands / "grep"
    grep.write_text(f'#!/bin/sh\n{shutil.which("grep")} "$@"\nexit 2\n', encoding="utf-8")
    grep.chmod(0o755)
    stop = [shutil.which("bash") or "bash", "-eo", "pipefail", str(script)]
    *targets, other = [
        subprocess.Popen(["bash", "-c", "read", f"/{marker}{name}"], stdin=subprocess.PIPE) for name in (*names, "/other")
    ]
    try:
        subprocess.run(stop, env={"PATH": str(commands)}, check=True, timeout=30)
        assert [process.wait(timeout=30) for process in targets] == [-15] * 3
        assert other.poll() is None
        subprocess.run(stop, env={"PATH": str(commands)}, check=True, timeout=30)
    finally:
        for process in (*targets, other):
            process.kill()
            process.communicate()


def test_required_result_waits_for_every_common_job_and_never_skips() -> None:
    jobs = _common_jobs()
    call = jobs.pop("required")
    # 表示名は、飛ばした時に`common-checks / required`、動かした時に`common-checks / required / result`になる。
    # pyfltr: allow-comment(外部制約)
    assert call["uses"] == "./.github/workflows/required-result.yaml"
    assert call["if"] == "${{ always() && inputs.required != 'false' }}"
    needs = call["needs"]
    assert isinstance(needs, list) and sorted(needs) == sorted(jobs)
    assert workflow_mapping(call["with"])["needs"] == "${{ toJSON(needs) }}"
    ((_, value),) = workflow_jobs(load_workflow_file("required-result.yaml")).items()
    result = workflow_mapping(value)
    assert result["name"] == "result"
    # 飛ばしたチェックは合格として扱われるため、依存ジョブの失敗でも取り消しでも動かす。 pyfltr: allow-comment(判断の理由)
    assert result["if"] == "${{ always() }}"
    *_, check = workflow_steps(result)
    assert "if" not in check
    assert check["run"] == "python3 scripts/ci_result.py"
    assert workflow_mapping(check["env"]) == {
        "NEEDS": "${{ inputs.needs }}",
        "RUST": "${{ inputs.rust }}",
        "BROWSER": "${{ inputs.browser }}",
        "INTERLEAVINGS": "${{ inputs.interleavings }}",
        "SCOPE_REASON": "${{ inputs.scope_reason }}",
    }


def test_required_result_runs_only_where_the_ruleset_needs_it() -> None:
    owner = workflow_mapping(workflow_jobs(load_workflow_file("ci.yaml"))["common-ci-owner"])
    assert workflow_mapping(owner["env"])["REQUIRED"] == (
        "${{ github.event_name == 'pull_request' || startsWith(github.ref, 'refs/heads/release/') }}"
    )
    assert workflow_mapping(owner["outputs"])["required"] == "${{ env.REQUIRED }}"


def test_common_jobs_are_skipped_only_by_the_conditions_the_result_knows() -> None:
    # 条件つきのジョブを足した時は、`scripts/ci_result.py`が`skipped`を許すジョブと、`ci.yaml`のステップ
    # 「全部の検査を実行する。飛ばすjob:」に書く名前も直す。 pyfltr: allow-comment(連動先)
    jobs = _common_jobs()
    # レーンの候補だけが省くジョブ。省いたrunの成功は、`scripts/ci_owner.py`が再利用しない。 pyfltr: allow-comment(連動先)
    platform = {
        "test-linux",
        "update-dotfiles-upgrade-windows",
        "test-windows-tests",
        "test-windows-codex",
        "test-windows-install",
    }
    assert {name: job["if"] for name, job in jobs.items() if "if" in job} == {
        **dict.fromkeys(platform, "inputs.platform != 'false'"),
        "rust-lint": "inputs.rust != 'false'",
        "browser-e2e-shards": "inputs.browser != 'false'",
        "candidate-scope": "inputs.candidate == 'true'",
        "interleaving": (
            "${{ !failure() && !cancelled() && "
            "(inputs.interleavings != '' || needs.candidate-scope.outputs.interleavings != '') }}"
        ),
        "python-lint": "${{ !failure() && !cancelled() }}",
        "required": "${{ always() && inputs.required != 'false' }}",
    }
    lint = workflow_jobs(load_workflow_file("python-lint.yaml"))
    skippable = {
        (name, str(step.get("name")), str(step["if"]))
        for name, job in {**jobs, **lint}.items()
        for step in workflow_steps(workflow_mapping(job))
        if "if" in step
        and step["if"] not in {"steps.checkout.outcome == 'failure'", "steps.checkout-retry.outcome == 'failure'"}
        and not re.match(r"\$\{\{ (?:failure|!cancelled)\(\)(?! && inputs)", str(step["if"]))
    }
    marker = "共通CI比較元: ${{ inputs.compare_base }} (attempt ${{ github.run_attempt }})"
    assert skippable == {
        ("test-windows-codex", "atk-launcherの検証", "${{ !cancelled() && inputs.rust != 'false' }}"),
        ("test-windows-codex", "atk.exeの検証", "inputs.rust != 'false'"),
        ("python-lint-other", marker, "github.event_name == 'push' && startsWith(github.ref, 'refs/heads/ci-candidate/')"),
    }


def test_called_workflows_receive_every_input() -> None:
    for name in ("ci.yaml", "common-checks.yaml"):
        for value in workflow_jobs(load_workflow_file(name)).values():
            job = workflow_mapping(value)
            if "uses" in job:
                called = load_workflow_file(str(job["uses"]).rsplit("/", 1)[1])
                inputs = workflow_mapping(workflow_mapping(workflow_mapping(called["on"])["workflow_call"])["inputs"])
                assert workflow_mapping(job["with"]).keys() == inputs.keys(), name


@pytest.mark.parametrize("name", sorted(path.name for path in (REPO_ROOT / ".github/workflows").glob("*.yaml")))
def test_every_job_fails_on_unintended_slowdown(name: str) -> None:
    text = (REPO_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    jobs = workflow_jobs(workflow_mapping(yaml.load(text, Loader=yaml.BaseLoader)))
    for job_name, job in jobs.items():
        # 再利用ワークフローを呼ぶジョブは上限を指定できず、呼ばれる側のジョブが持つ。 pyfltr: allow-comment(外部制約)
        if "uses" in workflow_mapping(job):
            continue
        minutes = str(workflow_mapping(job).get("timeout-minutes", ""))
        assert minutes.isdecimal() and 0 < int(minutes) < 360, job_name


@pytest.mark.parametrize("path", sorted((REPO_ROOT / ".github" / "workflows").glob("*.yaml")), ids=lambda path: path.name)
def test_every_job_limits_token_permissions(path: Path) -> None:
    workflow = workflow_mapping(yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
    if "permissions" in workflow:
        return
    for job_name, job in workflow_jobs(workflow).items():
        assert "permissions" in workflow_mapping(job), job_name


def test_diagnostic_logs_are_saved_when_job_times_out() -> None:
    saving = []
    for action in sorted((REPO_ROOT / ".github" / "actions").glob("*/action.yml")):
        runs = workflow_mapping(load_workflow_file(str(action))["runs"])
        for step in workflow_steps(runs):
            if str(step.get("uses", "")).endswith("/upload-diagnostic-logs"):
                saving.append(action.parent.name)
                expected = "${{ always() }}" if action.parent.name == "ci-test-linux" else "${{ failure() || cancelled() }}"
                assert step.get("if") == expected, action
    assert "ci-update-dotfiles-upgrade-windows" in saving
    assert "ci-test-linux" in saving


def test_diagnostic_log_uploads_stay_on_one_drive() -> None:
    action = REPO_ROOT / ".github" / "actions" / "upload-diagnostic-logs" / "action.yml"
    runs = workflow_mapping(load_workflow_file(str(action))["runs"])
    steps = workflow_steps(runs)
    (upgrade,) = (step for step in steps if step.get("if") == "always()" and "uses" in step)
    assert workflow_mapping(upgrade["with"])["path"] == "${{ runner.temp }}/upgrade-diagnostics/"
    for system, shell in (("Linux", "bash"), ("Windows", "pwsh")):
        condition = "${{ always() && runner.os == '" + system + "' }}"
        (collect,) = (step for step in steps if step.get("shell") == shell)
        assert collect["if"] == condition
        (upload,) = (step for step in steps if step.get("if") == condition and "uses" in step)
        assert steps.index(collect) < min(steps.index(upload), steps.index(upgrade))
        assert workflow_mapping(upload["with"])["path"] == "${{ runner.temp }}/" + system.lower() + "-diagnostics/"
    uploads = [step for step in steps if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
    assert len(uploads) == 3
    for step in uploads:
        settings = workflow_mapping(step["with"])
        assert settings["if-no-files-found"] == "ignore"
        assert settings["include-hidden-files"] == "true"
        assert settings["retention-days"] == "7"


@pytest.mark.skipif(os.name == "nt", reason="Linux導入ジョブのbashとpython3で検証する")
def test_linux_diagnostic_collection_runs_with_system_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    action = REPO_ROOT / ".github/actions/upload-diagnostic-logs"
    runs = workflow_mapping(load_workflow_file(str(action / "action.yml"))["runs"])
    (collect,) = (step for step in workflow_steps(runs) if step.get("shell") == "bash")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("RUNNER_OS", "Linux")
    monkeypatch.setenv("GITHUB_ACTION_PATH", str(action))
    log = Path("update-dotfiles-upgrade-x/home/.local/state/agent-toolkit/update.log")
    (tmp_path / log).parent.mkdir(parents=True)
    (tmp_path / log).write_text("stage=install token=example-install-value", encoding="utf-8")
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", str(collect["run"])], capture_output=True, check=True)
    assert not result.stdout and not result.stderr
    saved = (tmp_path / "upgrade-diagnostics" / log).read_text(encoding="utf-8")
    assert "stage=install" in saved and "example-install-value" not in saved and "[REDACTED]" in saved


def _makefile_variable(name: str) -> str:
    text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(name)} := (.+)$", text, flags=re.MULTILINE)
    assert match is not None, name
    return match.group(1).strip()


def test_ci_deps_check_matches_ci_container(workflow_data: dict[str, object]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["python-lint-other"])
    assert _makefile_variable("CI_CONTAINER_IMAGE") == workflow_mapping(job["container"])["image"]

    install = next(step for step in expanded_workflow_steps(job) if step.get("name") == "ネイティブ依存インストール")
    install_lines = [line.strip() for line in str(install["run"]).splitlines() if "apt-get install" in line]
    assert len(install_lines) == 1
    packages = install_lines[0].split("--no-install-recommends", 1)[1].split()
    assert _makefile_variable("CI_NATIVE_PACKAGES").split() == packages

    versions = {
        str(workflow_mapping(workflow_mapping(value)["env"])["UV_PYTHON"])
        for name, value in workflow_jobs(workflow_data).items()
        if name in {"python-lint-other", "pytest-root", "pytest-toolkit"}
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


@pytest.mark.skipif(os.name == "nt", reason="LinuxのCIジョブのbashで検証する")
@pytest.mark.parametrize(("scope", "label"), [("root", "直下"), ("toolkit", "toolkit")])
@pytest.mark.parametrize(("pytest_code", "xml", "check_code"), [(0, True, 0), (0, True, 1), (1, True, 0), (2, False, 0)])
def test_pytest_runs_once_and_saves_results(
    workflow_data: dict[str, object], tmp_path: Path, scope: str, label: str, pytest_code: int, xml: bool, check_code: int
) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)[f"pytest-{scope}"])
    steps = expanded_workflow_steps(job)
    (index,) = (i for i, step in enumerate(steps) if step.get("name") == f"Python 3.15 pytest {label}")
    test, annotate, upload = steps[index : index + 3]
    assert test["id"] == "pytest"
    assert str(test["run"]).startswith("set -euo pipefail\n")
    env = workflow_mapping(test["env"])
    assert env["TEST_SHARD"] == "${{ matrix.shard }}"
    shards = workflow_mapping(workflow_mapping(job["strategy"])["matrix"])["shard"]
    assert shards == (["1/1"] if scope == "root" else ["1/4", "2/4", "3/4", "4/4"])
    shard = "1/1" if scope == "root" else "2/4"
    artifact = f"pytest-{scope}-junit-{shard.replace('/', '-of-')}"
    junit = tmp_path / f"{artifact}.xml"
    output = tmp_path / "output"
    output.touch()
    stub = r"""
    uv() {
        printf '%s\n' "$*" >> "$RUNNER_TEMP/calls"
        if [[ "$3" == pytest ]]; then
            if [[ "$XML" == yes ]]; then touch "${5#--junitxml=}"; fi
            return "$PYTEST_CODE"
        fi
        return "$CHECK_CODE"
    }
    """
    result = subprocess.run(
        ["bash", "-c", stub + str(test["run"])],
        env=dict(
            os.environ,
            RUNNER_TEMP=str(tmp_path),
            GITHUB_OUTPUT=str(output),
            TEST_SHARD=shard,
            PYTEST_SCOPE=str(env["PYTEST_SCOPE"]),
            XML="yes" if xml else "no",
            PYTEST_CODE=str(pytest_code),
            CHECK_CODE=str(check_code),
        ),
        check=False,
    )
    assert result.returncode == (pytest_code or check_code)
    command, *checks = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    prefix = f"run --frozen pytest -v --junitxml={junit} --maxfail=0 --test-shard={shard} "
    assert command.startswith(prefix)
    targets = command.removeprefix(prefix)
    if scope == "root":
        assert "ci_workflow_test.py" in targets and "agent-toolkit/" not in targets
        assert "pytools/dirsize_browser_test.py" not in targets
    else:
        assert targets == "agent-toolkit"
    assert checks == ([] if pytest_code else [f"run --frozen python scripts/golden_paths.py check-junit {junit}"])
    assert output.read_text(encoding="utf-8").splitlines() == ([f"junit={junit}", f"artifact={artifact}"] if xml else [])
    assert "steps.pytest.outputs.junit != ''" in str(annotate["if"])
    assert workflow_mapping(annotate["env"])["JUNIT"] == "${{ steps.pytest.outputs.junit }}"
    assert str(upload["uses"]).startswith("actions/upload-artifact@")
    assert upload["if"] == "${{ !cancelled() && steps.pytest.outputs.junit != '' }}"
    assert "continue-on-error" not in test and "continue-on-error" not in upload
    assert workflow_mapping(upload["with"]) == {
        "name": "${{ steps.pytest.outputs.artifact }}",
        "path": "${{ steps.pytest.outputs.junit }}",
        "if-no-files-found": "error",
    }


def test_every_junit_xml_is_annotated_on_failure() -> None:
    found: set[str] = set()
    for path in sorted((REPO_ROOT / ".github").rglob("*.y*ml")):
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        holders = [document["runs"]] if "runs" in document else list(document.get("jobs", {}).values())
        for holder in holders:
            steps = holder.get("steps", [])
            for step, following in itertools.pairwise([*steps, {}]):
                if "--junitxml" not in step.get("run", ""):
                    continue
                found.add(path.name if path.name != "action.yml" else path.parent.name)
                assert "scripts/ci_annotations.py junit" in following.get("run", ""), path
                assert f"failure() && steps.{step['id']}.outcome == 'failure'" in following["if"], path
    assert found == {"common-checks.yaml", "python-lint.yaml", "ci-test-linux", "ci-test-windows", "ci-browser-e2e"}


def test_container_jobs_keep_dependencies_in_job_local_memory(workflow_data: dict[str, object]) -> None:
    lint = yaml.load((REPO_ROOT / ".github/workflows/python-lint.yaml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    jobs = {**workflow_jobs(workflow_data), **workflow_jobs(lint)}
    found = set()
    for name, value in jobs.items():
        job = workflow_mapping(value)
        steps = workflow_steps(job) if "steps" in job else []
        sync = next((i for i, step in enumerate(steps) if step.get("uses") == "./.github/actions/prepare-python-check"), None)
        if sync is None:
            continue
        found.add(name)
        assert "--tmpfs /opt/pytest-env:exec,size=3g" in str(workflow_mapping(job["container"])["options"]), name
        assert "ln -s /opt/pytest-env .venv" in [step.get("run") for step in steps[:sync]], name
    assert found == {"pytest-root", "python-lint-other"}


def test_toolkit_pytest_allows_user_namespaces_on_the_runner(workflow_data: dict[str, object]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["pytest-toolkit"])
    assert job["runs-on"] == "ubuntu-latest" and "container" not in job
    names = [step.get("name") for step in workflow_steps(job)]
    allow = names.index("一般ユーザーの名前空間を許可")
    assert allow < names.index("Python 3.15 pytest toolkit")
    assert "kernel.apparmor_restrict_unprivileged_userns=0" in str(workflow_steps(job)[allow]["run"])


def test_root_pytest_runs_every_shard(workflow_data: dict[str, object]) -> None:
    root = workflow_mapping(workflow_jobs(workflow_data)["pytest-root"])
    strategy = workflow_mapping(root["strategy"])
    assert strategy["fail-fast"] == "false"
    assert workflow_mapping(strategy["matrix"])["shard"] == ["1/1"]


def test_browser_e2e_allows_slow_setup_and_cleanup(workflow_data: dict[str, object]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["browser-e2e-shards"])
    assert job["runs-on"] == "ubuntu-latest" and "container" not in job
    run = next(step for step in workflow_steps(job) if step.get("uses") == "./.github/actions/ci-browser-e2e")
    run_seconds = int(str(run["timeout-minutes"])) * 60
    assert 120 + 475 / 0.72 + 7 <= run_seconds <= 16 * 60
    assert int(str(job["timeout-minutes"])) * 60 >= 5 * 60 + 365 + 120 + 475 / 0.72 + 7


def test_browser_e2e_preserves_junit_cpu_data_without_changing_test_result(workflow_data: dict[str, object]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["browser-e2e-shards"])
    assert job["strategy"] == {"fail-fast": "false", "matrix": {"shard": ["1/5", "2/5", "3/5", "4/5", "5/5"]}}
    steps = expanded_workflow_steps(job)
    e2e = next(step for step in steps if step.get("uses") == "./.github/actions/ci-browser-e2e")
    assert job["if"] == "inputs.browser != 'false'" and "if" not in e2e
    assert e2e["with"] == {"shard": "${{ matrix.shard }}"}
    names = [step.get("name") for step in steps]
    pytest_index = names.index("ブラウザーE2E")
    pytest_step, _, failure, upload = steps[pytest_index : pytest_index + 4]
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
    assert command.strip().endswith(
        '--junitxml="$junit" --test-shard="$TEST_SHARD"\nuv run python scripts/ci_skipped_tests.py --browser "$junit"'
    )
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
    summary = steps[pytest_index + 4]
    assert summary["continue-on-error"] == "true"
    assert summary["if"] == "${{ !cancelled() }}"
    values = workflow_mapping(summary["env"])
    assert values["UV_STATUS"] == "${{ steps.uv.outcome }}"
    assert values["DEPENDENCY_STATUS"] == "${{ steps.dependencies.outcome }}"
    assert values["CHROMIUM_STATUS"] == "${{ steps.chromium.outcome }}"
    assert values["JUNIT_ID"] == "${{ steps.junit.outputs.artifact-id }}"
    assert values["EVIDENCE_ID"] == "${{ steps.evidence.outputs.artifact-id }}"
    assert "試験の開始前に失敗" in str(summary["run"])
    assert '>> "$GITHUB_STEP_SUMMARY"' in str(summary["run"])


def test_linux_runs_install_even_when_upgrade_fails(workflow_data: dict[str, object]) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)["test-linux"])
    checkout, *_ = workflow_steps(job)
    assert "ref" not in workflow_mapping(checkout["with"])
    steps = expanded_workflow_steps(job)
    names = [str(step.get("name", "")) for step in steps]
    placement, upgrade, install, verify, lint, glab, vm_tests = (
        names.index(name)
        for name in (
            "検証の準備",
            "旧バージョンからの更新と結果確認",
            "install.sh 実行",
            "主要ファイルの存在確認",
            "PowerShellスクリプトの静的検査",
            "glabの導入",
            "pytestのジョブで動かせない試験",
        )
    )
    assert placement < upgrade < install < verify < lint < glab < vm_tests
    assert 'echo "TMPDIR=$RUNNER_TEMP" >> "$GITHUB_ENV"' in str(steps[placement]["run"])
    assert "continue-on-error" not in steps[upgrade]
    assert steps[install]["id"] == "install"
    assert steps[install]["if"] == steps[lint]["if"] == "${{ !cancelled() && steps.prepared.outcome == 'success' }}"
    assert steps[verify]["if"] == "${{ !cancelled() && steps.install.outcome == 'success' }}"
    limits = [str(steps[index]["run"]) for index in (upgrade, install, verify)]
    assert ["ci_linux_phase.sh upgrade 6m" in limits[0], "ci_linux_phase.sh install 4m" in limits[1]] == [True, True]
    assert "ci_linux_phase.sh verify-install 45s" in limits[2]
    assert "ci_linux_phase.sh powershell-lint 2m bash scripts/ci_powershell_lint.sh" in str(steps[lint]["run"])
    assert "ci_linux_phase.sh glab 1m bash scripts/ci_install_glab.sh" in str(steps[glab]["run"])
    assert steps[glab]["if"] == steps[vm_tests]["if"] == "${{ !cancelled() && steps.prepared.outcome == 'success' }}"
    assert "ci_linux_phase.sh vm-tests 5m" in str(steps[vm_tests]["run"])
    command = str(steps[vm_tests]["run"])
    assert command.index("--junitxml=") < command.index('[[ -f "$junit" ]]') < command.index('echo "junit=$junit"')
    for step in steps[vm_tests + 1 : vm_tests + 3]:
        assert "steps.vm-tests.outputs.junit != ''" in str(step["if"])
    assert int(str(job["timeout-minutes"])) * 60 >= 5 * 60 + 6 * 60 + 4 * 60 + 45 + 2 * 60 + 60 + 5 * 60 + 120


def test_skipped_tests_compares_every_job_that_runs_all_tests(workflow_data: dict[str, object]) -> None:
    jobs = workflow_jobs(workflow_data)
    job = workflow_mapping(jobs["skip-check"])
    assert job["needs"] == ["test-linux", "test-windows-tests", "pytest-root", "pytest-toolkit"] and "if" not in job
    # ブランチのCIの確認（`merge_verification.py`）が、飛ばした時に試験の未実行とみなす名前にしない。
    # pyfltr: allow-comment(連動先)
    assert "test" not in str(job["name"])
    steps = {step.get("name"): step for step in workflow_steps(job)}
    vm_steps = expanded_workflow_steps(workflow_mapping(jobs["test-linux"]))
    command = next(str(step["run"]) for step in vm_steps if step.get("id") == "vm-tests")
    assert "pytest -v -m linux_vm --maxfail=0" in command
    names = [
        str(workflow_mapping(step["with"])["name"])
        for step in vm_steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    download = str(steps["どのjobでも動かなかった試験の検出"]["run"])
    assert "linux-vm-junit" in names
    assert "--pattern 'pytest-*-junit-*' --pattern linux-vm-junit" in download


@pytest.mark.parametrize(
    ("job_name", "previous", "condition", "settings"),
    [
        (
            "rust-lint",
            "./.github/actions/ci-rust-lint",
            "${{ !cancelled() }}",
            {"target": "x86_64-unknown-linux-musl", "binary": "atk-launcher"},
        ),
        (
            "test-windows-codex",
            "./dotfiles/.github/actions/ci-codex-windows",
            "${{ !cancelled() && inputs.rust != 'false' }}",
            {"source": "dotfiles", "target": "x86_64-pc-windows-msvc", "binary": "atk-launcher.exe"},
        ),
    ],
)
def test_launcher_checks_run_after_a_failure_without_publishing_rights(
    workflow_data: dict[str, object], job_name: str, previous: str, condition: str, settings: dict[str, str]
) -> None:
    job = workflow_mapping(workflow_jobs(workflow_data)[job_name])
    before, launcher = [step for step in workflow_steps(job) if str(step.get("uses", "")).startswith("./")][-2:]
    assert before["uses"] == previous
    assert launcher["name"] == "atk-launcherの検証"
    assert str(launcher["uses"]).endswith("/.github/actions/ci-atk-launcher")
    assert launcher["if"] == condition
    assert workflow_mapping(launcher["with"]) == settings
    assert "permissions" not in job
    build = next(step for step in expanded_workflow_steps(job) if step.get("name") == "atk-launcherのビルドと試験")
    for command in ("cargo fmt --check", "cargo clippy --locked", "cargo test --locked", "cargo build --release --locked"):
        assert command in str(build["run"])


def test_common_jobs_fit_in_the_parallel_job_limit(workflow_data: dict[str, object]) -> None:
    count = 0
    for name, value in workflow_jobs(workflow_data).items():
        job = workflow_mapping(value)
        # interleavingと静的検査はcandidate-scopeの、skip-checkとresultは他の各ジョブの終了後に、入れ替わりで動く。
        # 再利用ワークフローを呼ぶジョブは、実行枠を使わない。 pyfltr: allow-comment(判断の理由)
        if (
            name in {"candidate-scope", "interleaving", "skip-check", "result"}
            or "uses" in job
            or name.endswith(("-build", "-version"))
        ):
            continue
        matrix = workflow_mapping(workflow_mapping(job.get("strategy", {})).get("matrix", {}))
        shards = matrix.get("shard", [""])
        assert isinstance(shards, list)
        count += len(shards)
    assert count < 20


def test_only_the_default_branch_saves_caches() -> None:
    # ほかのブランチが保存した分は互いに読めず、上限の10GBを埋めて、使う分まで追い出す。 pyfltr: allow-comment(外部制約)
    master = "github.ref == 'refs/heads/master'"
    settings = {"jdx/mise-action": "cache_save", "Swatinem/rust-cache": "save-if"}
    files = (*(REPO_ROOT / ".github/workflows").glob("*.yaml"), *(REPO_ROOT / ".github/actions").glob("*/action.yml"))
    checked = set()
    for path in files:
        data = load_workflow_file(str(path))
        jobs = workflow_jobs(data).values() if "jobs" in data else [data["runs"]]
        for step in (step for job in jobs if "steps" in (found := workflow_mapping(job)) for step in workflow_steps(found)):
            action = str(step.get("uses", "")).partition("@")[0]
            assert action != "actions/cache", f"{path}: 保存の条件を付けられるactions/cache/saveを使う"
            if action in settings:
                assert workflow_mapping(step["with"])[settings[action]] == f"${{{{ {master} }}}}", path
            elif action == "actions/cache/save":
                assert str(step["if"]).startswith(f"{master} && "), path
            else:
                continue
            checked.add(action)
    assert checked == {*settings, "actions/cache/save"}


def test_removal_registry_expiry_runs_only_in_scheduled_audit() -> None:
    audit = yaml.safe_load((REPO_ROOT / ".github/workflows/audit.yaml").read_text(encoding="utf-8"))
    command = "uv run --frozen python -m pytools._internal.removal_registry_report"
    steps = audit["jobs"]["removal-registry"]["steps"]
    assert any(step.get("run") == command for step in steps)
    assert set(audit[True]) == {"schedule", "workflow_dispatch"}
    ci_text = (REPO_ROOT / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
    assert "removal_registry_report" not in ci_text


def test_interleaving_mutants_run_only_in_scheduled_audit() -> None:
    audit = yaml.safe_load((REPO_ROOT / ".github/workflows/audit.yaml").read_text(encoding="utf-8"))
    steps = audit["jobs"]["interleaving-mutants"]["steps"]
    assert any(step.get("run") == "uv run --frozen python scripts/run_interleaving_mutants.py" for step in steps)
    ci_text = (REPO_ROOT / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
    assert "run_interleaving_mutants" not in ci_text
    assert "_INTERLEAVINGS_MUTANT" not in ci_text


@pytest.mark.skipif(os.name == "nt", reason="Linux Auditジョブのbashで検証する")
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


@pytest.mark.parametrize("git_rc", [0, 23])
def test_rust_audit_requires_complete_nul_delimited_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_rc: int
) -> None:
    audit = load_workflow_file("audit.yaml")
    steps = workflow_steps(workflow_mapping(workflow_jobs(audit)["rust-audit"]))
    script = next(str(step["run"]) for step in steps if step.get("name") == "Rust依存の監査")
    lock = "name\nwith space/Cargo.lock"
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("LOCK", lock)
    command = (
        """
git() {
  [[ $1 == ls-files && $2 == -z ]] || return 2
  printf '%s\\0' "$LOCK"
  return """
        + str(git_rc)
        + """
}
mise() {
  [[ $6 == "$LOCK" ]] || return 3
  echo '{"vulnerabilities":{"found":false}}'
}
"""
    )
    result = subprocess.run(["bash", "-c", command + script], capture_output=True, check=False)
    assert result.returncode == git_rc, result.stdout + result.stderr
