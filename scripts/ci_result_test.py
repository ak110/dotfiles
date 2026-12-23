"""必須checkの成功・失敗・意図した省略をCLIの終了コードで検証する。"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import ci_owner
import pytest
import yaml
from agent_toolkit._atk.wi import merge_verification
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git
from ci_result import main as check_ci_result


@pytest.mark.parametrize("owns", ["true", "false", ""])
@pytest.mark.parametrize("result", ["success", "failure", "skipped", "cancelled"])
@pytest.mark.parametrize("job", ["browser-e2e-shards", "python-lint"])
def test_required_check_result(
    tmp_path: Path,
    owns: str,
    result: str,
    job: str,
) -> None:
    environment = {
        **os.environ,
        "OWNS": owns,
        "OWNER_REASON": "release PRの非所有run",
        "NEEDS": json.dumps({"common-ci-owner": {"result": "success"}, job: {"result": result}}),
        "PYTHONIOENCODING": "utf-8",
    }
    process = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("ci_result.py"))],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=10,
    )
    expected = owns == "false" or (owns == "true" and result == "success")
    assert process.returncode == (0 if expected else 1), process.stderr
    shell_notice = Path(__file__).with_name("mistake_notice.txt").read_text(encoding="utf-8").strip()
    assert process.stdout.splitlines().count(shell_notice) == (0 if expected else 1)
    assert ("うっかり防止" in process.stdout and "自分で進めて" in process.stdout) == (not expected)
    if owns == "false":
        assert environment["OWNER_REASON"] in process.stdout


_LINUX_RESULTS = {
    "current": {"result": "success", "outputs": {"attempt": "2"}},
    "previous": {"result": "success", "outputs": {"attempt": "1"}},
    "no-output": {"result": "success", "outputs": {}},
    "failed": {"result": "failure", "outputs": {"attempt": "2"}},
    "skipped": {"result": "skipped", "outputs": {"attempt": "2"}},
    "cancelled": {"result": "cancelled", "outputs": {"attempt": "2"}},
    "no-result": {"outputs": {"attempt": "2"}},
    "missing-job": None,
}


@pytest.mark.parametrize("install", _LINUX_RESULTS)
@pytest.mark.parametrize("upgrade", _LINUX_RESULTS)
def test_linux_checks_both_child_results_in_same_attempt(monkeypatch: pytest.MonkeyPatch, install: str, upgrade: str) -> None:
    needs = {"common-ci-owner": {"result": "success"}}
    for kind, state in (("install", install), ("upgrade", upgrade)):
        if evidence := _LINUX_RESULTS[state]:
            needs[f"test-linux-{kind}"] = evidence
    monkeypatch.setenv("OWNS", "true")
    monkeypatch.setenv("NEEDS", json.dumps(needs))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(sys, "argv", ["ci_result.py", "--linux"])
    assert check_ci_result() == (0 if install == upgrade == "current" else 1)


@pytest.mark.parametrize(("owns", "expected"), [("false", 0), ("true", 1), ("", 1)])
def test_linux_missing_current_attempt(monkeypatch: pytest.MonkeyPatch, owns: str, expected: int) -> None:
    needs = {
        "common-ci-owner": {"result": "success"},
        "test-linux-install": _LINUX_RESULTS["current"],
        "test-linux-upgrade": _LINUX_RESULTS["current"],
    }
    monkeypatch.setenv("OWNS", owns)
    monkeypatch.setenv("OWNER_REASON", "別のrunに検証がある")
    monkeypatch.setenv("NEEDS", json.dumps(needs))
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT", raising=False)
    monkeypatch.setattr(sys, "argv", ["ci_result.py", "--linux"])
    assert check_ci_result() == expected


def _workflow_job_names() -> set[str]:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root / ".github/workflows/ci.yaml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    names = set()
    for job_id, job in workflow["jobs"].items():
        name = job.get("name", job_id)
        if expanded := re.search(r"\|\| '([^']+)'", name):
            names.add(expanded[1])
        elif formatted := re.search(r"\|\| format\('([^']+)', matrix\.(\w+)\)", name):
            values = job["strategy"]["matrix"][formatted[2]]
            if isinstance(values, str):
                owner_values = re.search(r"&& '(\[[^']+\])' \|\|", values)
                assert owner_values is not None, values
                values = json.loads(owner_values[1])
            names.update(formatted[1].format(value) for value in values)
        elif job_id in {"statusline-build", "atk-launcher-build"}:
            names.update(name.replace("${{ matrix.os }}", entry["os"]) for entry in job["strategy"]["matrix"]["include"])
        else:
            names.add(name)
    return names


def _result_job_names() -> dict[str, str]:
    """結果をまとめるjobの、動いた時の表示名と、飛ばされた時にGitHubが返す評価前の表示名の対応。  pyfltr: allow-comment"""
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root / ".github/workflows/ci.yaml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    names = [job["name"] for job_id, job in workflow["jobs"].items() if job_id.endswith("-result")]
    return {name.rsplit("'", 2)[1]: name.removeprefix("${{ ").removesuffix(" }}") for name in names}


def test_merge_verification_recognizes_the_jobs_that_only_summarize() -> None:
    skipped = set(_result_job_names().values())
    assert len(skipped) == 6
    assert all(merge_verification._SKIPPED_RESULT_JOB.fullmatch(name) for name in skipped)


def test_develop_reuse_compares_the_base_used_by_candidate_checks() -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root / ".github/workflows/ci.yaml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    owner = workflow["jobs"]["common-ci-owner"]
    owner_step = next(step for step in owner["steps"] if step.get("id") == "owner")
    scope_step = next(step for step in owner["steps"] if step.get("id") == "scope")
    assert owner_step["env"]["BEFORE_SHA"] == scope_step["env"]["BEFORE_SHA"] == "${{ github.event.before }}"
    assert owner["outputs"]["compare_base"] == "${{ steps.scope.outputs.compare_base || steps.owner.outputs.lint_base }}"
    assert owner["outputs"]["lint"] == "${{ steps.owner.outputs.lint }}"

    steps = workflow["jobs"]["python-lint"]["steps"]
    lint = next(step for step in steps if step.get("id") == "pyfltr")
    perf = next(step for step in steps if step.get("id") == "perf")
    base = "${{ needs.common-ci-owner.outputs.compare_base }}"
    assert lint["env"]["CLAUDE_SETTINGS_BASE"] == perf["env"]["AGENT_TOOLKIT_PERF_BASE"] == base
    marker = next(step for step in steps if step.get("name", "").startswith("共通CI比較元: "))
    assert marker["name"] == f"共通CI比較元: {base} (attempt ${{{{ github.run_attempt }}}})"
    assert steps.index(lint) < steps.index(perf) < steps.index(marker)


@pytest.mark.parametrize(
    "evidence",
    [
        "complete",
        "observed-attempt",
        "plugin-failed",
        "plugin-running",
        "retired-lint-failed",
        "rust-step-missing",
        "linux-upgrade-step-missing",
        "linux-install-missing",
        "unexpanded-skipped",
        "unexpanded-in-progress",
        "unexpanded-failure",
        "unexpanded-success",
        "statusline-built",
        "statusline-build-failed",
        "statusline-version-skipped",
        "unknown-skipped",
        "missing",
        "skipped",
        "neutral",
        "non-owner",
        "browser-first-step-skipped",
        "browser-second-step-skipped",
        "missing-atk-launcher-build",
        "failed-atk-launcher-build",
        "skipped-atk-launcher-build",
        "missing-python-lint",
        "failed-python-lint",
        "root-shard-step-cancelled",
        "interleaving-skipped",
        "interleaving-failed",
    ],
)
def test_master_reuses_only_a_complete_owner_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: str) -> None:
    project, second = "example/dotfiles", "release-sha"
    run = {
        "id": 21,
        "run_attempt": 2,
        "status": "completed",
        "conclusion": "success",
        "head_sha": second,
        "head_branch": "release/2026-12-05-08",
        "event": "push",
        "head_repository": {"full_name": project},
        "html_url": "https://example.org/actions/runs/21",
    }
    jobs = _complete_owner_jobs()
    unix_job = next(job for job in jobs if job["name"] == "test-linux")
    if evidence.startswith("unexpanded-"):
        jobs[:] = [job for job in jobs if not job["name"].startswith("statusline-build (")]
        conclusion = evidence.removeprefix("unexpanded-")
        jobs.append(
            {
                "name": "statusline-build (${{ matrix.os }})",
                "status": "in_progress" if conclusion == "in-progress" else "completed",
                "conclusion": None if conclusion == "in-progress" else conclusion,
            }
        )
    elif evidence in {"observed-attempt", "retired-lint-failed"}:
        jobs[:] = [job for job in jobs if not job["name"].startswith("statusline-build (")]
        jobs.extend(
            [
                {"name": "statusline-build (${{ matrix.os }})", "status": "completed", "conclusion": "skipped"},
                {
                    "name": "pylint (3.15) (cross-module)",
                    "status": "completed",
                    "conclusion": "success" if evidence == "observed-attempt" else "failure",
                },
            ]
        )
        assert len(jobs) == 35
    elif evidence in {"plugin-failed", "plugin-running"}:
        plugin = next(job for job in jobs if job["name"] == "plugin-version")
        if evidence == "plugin-running":
            plugin.update(status="in_progress", conclusion=None)
        else:
            plugin["conclusion"] = "failure"
    elif evidence in {"statusline-built", "statusline-build-failed"}:
        for job in jobs:
            if job["name"].startswith("statusline-build ("):
                job["conclusion"] = "success" if evidence == "statusline-built" else "failure"
    elif evidence == "statusline-version-skipped":
        next(job for job in jobs if job["name"] == "statusline-version")["conclusion"] = "skipped"
    elif evidence == "rust-step-missing":
        next(job for job in jobs if job["name"] == "rust-lint")["steps"].clear()
    elif evidence == "linux-upgrade-step-missing":
        next(job for job in jobs if job["name"] == "test-linux (upgrade)")["steps"].clear()
    elif evidence == "linux-install-missing":
        jobs.remove(next(job for job in jobs if job["name"] == "test-linux (install)"))
    elif evidence == "root-shard-step-cancelled":
        next(job for job in jobs if job["name"] == "pytest (3.15, 2/2)")["steps"][0]["conclusion"] = "cancelled"
    elif evidence == "unknown-skipped":
        jobs.append({"name": "other-build (${{ matrix.os }})", "status": "completed", "conclusion": "skipped"})
    elif evidence == "missing":
        jobs.remove(unix_job)
    elif evidence in {"skipped", "neutral"}:
        unix_job["conclusion"] = evidence
    elif evidence == "non-owner":
        unix_job["name"] = "test-linux (non-owner)"
    elif evidence in {"browser-first-step-skipped", "browser-second-step-skipped"}:
        name = "browser-e2e (1/3)" if evidence == "browser-first-step-skipped" else "browser-e2e (3/3)"
        next(job for job in jobs if job["name"] == name)["steps"][0]["conclusion"] = "skipped"
    elif evidence.endswith("-atk-launcher-build"):
        build = next(job for job in jobs if job["name"] == "atk-launcher-build (windows-latest)")
        if evidence == "missing-atk-launcher-build":
            jobs.remove(build)
        else:
            build["conclusion"] = "failure" if evidence == "failed-atk-launcher-build" else "skipped"
    elif evidence == "missing-python-lint":
        jobs.remove(next(job for job in jobs if job["name"] == "python-lint-other (3.15)"))
    elif evidence.startswith("interleaving-"):
        job = next(job for job in jobs if job["name"] == "interleaving")
        job["conclusion"] = "skipped" if evidence == "interleaving-skipped" else "failure"
    elif evidence == "failed-python-lint":
        next(job for job in jobs if job["name"] == "python-lint-other (3.15)")["conclusion"] = "failure"

    def pages(path: str, key: str) -> list[dict[str, Any]]:
        if key == "workflow_runs":
            assert path.startswith(f"repos/{project}/actions/workflows/ci.yaml/runs?event=push&")
            assert f"head_sha={second}" in path
            return [run]
        assert path == f"repos/{project}/actions/runs/21/attempts/2/jobs?per_page=100"
        return jobs

    monkeypatch.setattr(ci_owner, "_paginated", pages)
    monkeypatch.setattr(ci_owner, "_second_parent_for_reuse", lambda _sha: second)
    output = _owner_input(tmp_path, monkeypatch, "master-sha")
    ci_owner.main()
    reuses = evidence in {
        "complete",
        "observed-attempt",
        "unexpanded-skipped",
        "unexpanded-success",
        "statusline-built",
        "interleaving-skipped",
    }
    assert output.read_text(encoding="utf-8").splitlines()[0] == f"owns={str(not reuses).lower()}"


def _complete_owner_jobs() -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = [
        {"name": name, "status": "completed", "conclusion": "success", "steps": []} for name in _workflow_job_names()
    ]
    selected = {
        "test-linux (upgrade)": "Linuxの旧版更新",
        "test-linux (install)": "Linuxの新規導入と結果確認",
        **{f"browser-e2e ({shard}/3)": "ブラウザーE2Eの実行" for shard in range(1, 4)},
        "pytest (3.15, 1/2)": "Python 3.15 pytest 直下",
        "pytest (3.15, 2/2)": "Python 3.15 pytest 直下",
        **{f"pytest-toolkit (3.15, {shard}/8)": "Python 3.15 pytest toolkit" for shard in range(1, 9)},
        "rust-lint": "Rust検証の実行",
    }
    for job in jobs:
        if job["name"] == "plugin-version" or job["name"].startswith("statusline-build ("):
            job["conclusion"] = "skipped"
        if step := selected.get(job["name"]):
            job["steps"] = [{"name": step, "conclusion": "success"}]
    return jobs


def _owner_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sha: str) -> Path:
    output = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("RELEASE_PULL_REQUEST", "false")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/master")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/dotfiles")
    monkeypatch.setenv("GITHUB_SHA", sha)
    return output


@pytest.mark.parametrize("case", ["same-tree", "single-parent", "different-tree", "not-ancestor"])
def test_master_ci_reuse_requires_a_same_tree_two_parent_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repository = init_repository(tmp_path / "repo")
    monkeypatch.chdir(repository)
    (repository / "initial").write_text("start\n", encoding="utf-8")
    commit_all(repository, "initial")
    base = run_git(repository, "branch", "--show-current").stdout.strip()
    run_git(repository, "switch", "-c", "for-ci")
    (repository / "tracked").write_text("release\n", encoding="utf-8")
    commit_all(repository, "release")
    second = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    if case != "single-parent":
        run_git(repository, "switch", base)
        if case == "not-ancestor":
            (repository / "other").write_text("master\n", encoding="utf-8")
            commit_all(repository, "other")
        run_git(repository, "merge", "--no-ff", "--no-commit", "for-ci")
        if case == "different-tree":
            (repository / "other").write_text("merge-only\n", encoding="utf-8")
        commit_all(repository, "merge")
    queried = []

    def runs(_repository: str, sha: str) -> list[dict[str, Any]]:
        queried.append(sha)
        return []

    output = _owner_input(tmp_path, monkeypatch, run_git(repository, "rev-parse", "HEAD").stdout.strip())
    monkeypatch.setattr(ci_owner, "_push_runs", lambda repository, sha, _prefix: runs(repository, sha))
    ci_owner.main()
    assert output.read_text(encoding="utf-8").splitlines()[0] == "owns=true"
    assert queried == ([second] if case == "same-tree" else [])


@pytest.mark.parametrize(
    "candidate",
    [
        "success",
        "failure",
        "other-branch",
        "other-sha",
        "other-repository",
        "absent",
        "failed-common-job",
        "missing-common-job",
        "unexecuted-common-step",
        "unexecuted-toolkit-step",
        "unexecuted-lint-step",
        "unexecuted-comparison",
        "failed-statusline-job",
        "empty-base",
        "different-base",
        "missing-marker",
        "conflicting-marker",
        "wrong-attempt",
        "unexecuted-marker",
        "recovered-linux-job",
    ],
)
def test_develop_reuses_the_candidate_run_of_the_same_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, candidate: str
) -> None:
    project, sha = "example/dotfiles", "a" * 40
    base = "c" * 40
    run = {
        "id": 31,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "failure" if candidate == "failure" else "success",
        "head_sha": "b" * 40 if candidate == "other-sha" else sha,
        "head_branch": "feature/x" if candidate == "other-branch" else "ci-candidate/aaaaaaaaaaaa",
        "event": "push",
        "head_repository": {"full_name": "fork/dotfiles" if candidate == "other-repository" else project},
        "html_url": "https://example.org/actions/runs/31",
        "run_started_at": "2026-12-20T01:00:00Z",
    }
    jobs = _complete_owner_jobs()
    result_names = _result_job_names()
    assert len(result_names) == 6
    for job in jobs:
        job["started_at"] = "2026-12-20T01:01:00Z"
        if skipped := result_names.get(job["name"]):
            job.update(name=skipped, conclusion="skipped")
    statusline = next(job for job in jobs if job["name"] == "statusline-version")
    statusline["conclusion"] = "failure" if candidate == "failed-statusline-job" else "skipped"
    linux = next(job for job in jobs if job["name"] == "test-linux (install)")
    if candidate == "failed-common-job":
        linux["conclusion"] = "failure"
    elif candidate == "missing-common-job":
        jobs.remove(linux)
    elif candidate == "unexecuted-common-step":
        linux["steps"][0]["conclusion"] = "skipped"
    elif candidate == "recovered-linux-job":
        linux["started_at"] = "2026-12-20T00:30:00Z"
    elif candidate == "unexecuted-toolkit-step":
        next(job for job in jobs if job["name"] == "pytest-toolkit (3.15, 2/8)")["steps"][0]["conclusion"] = "skipped"
    lint = next(job for job in jobs if job["name"] == "python-lint-other (3.15)")
    lint["steps"] = [
        {"name": "Python 3.15 pytest以外の検査", "conclusion": "skipped" if candidate == "unexecuted-lint-step" else "success"},
        {
            "name": "性能回帰の旧版対照と基点比較",
            "conclusion": "skipped" if candidate == "unexecuted-comparison" else "success",
        },
    ]
    if candidate != "missing-marker":
        recorded_base = "d" * 40 if candidate == "different-base" else base
        attempt = 2 if candidate == "wrong-attempt" else 1
        lint["steps"].append(
            {
                "name": f"共通CI比較元: {recorded_base} (attempt {attempt})",
                "conclusion": "skipped" if candidate == "unexecuted-marker" else "success",
            }
        )
    if candidate == "conflicting-marker":
        lint["steps"].append({"name": f"共通CI比較元: {'d' * 40} (attempt 1)", "conclusion": "success"})

    def pages(path: str, key: str) -> list[dict[str, Any]]:
        if key == "workflow_runs":
            assert f"head_sha={sha}" in path
            return [] if candidate == "absent" else [run]
        assert path == f"repos/{project}/actions/runs/31/attempts/1/jobs?per_page=100"
        return jobs

    monkeypatch.setattr(ci_owner, "_paginated", pages)
    monkeypatch.setattr(ci_owner.ci_scope, "compare_base", lambda _event, _sha: "" if candidate == "empty-base" else base)
    output = _owner_input(tmp_path, monkeypatch, sha)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/develop")
    ci_owner.main()
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    reused = candidate in {"success", "different-base"}
    assert values["owns"] == str(not reused).lower()
    # 候補の後のpushで比較元が変わった時は、比較元に依存する検査だけをやり直す。  pyfltr: allow-comment
    assert values["lint"] == str(candidate != "success").lower()
    assert values["lint_base"] == (base if candidate == "different-base" else "")
    if reused:
        assert "統合候補のCI https://example.org/actions/runs/31" in values["reason"]


def test_develop_prefers_the_candidate_run_with_the_same_base(monkeypatch: pytest.MonkeyPatch) -> None:
    bases = {1: "d" * 40, 2: "c" * 40}
    runs = [
        (
            {"id": number, "run_attempt": 1, "run_started_at": ""},
            [{"name": "python-lint-other (3.15)", "steps": _lint_steps(base)}],
        )
        for number, base in bases.items()
    ]
    monkeypatch.setattr(ci_owner, "_successful_runs", lambda *_args: runs)
    monkeypatch.setattr(ci_owner, "_has_required_checks", lambda *_args, **_kwargs: True)
    assert ci_owner._reusable_candidate_run("example/dotfiles", "a" * 40, "c" * 40) == (runs[1][0], True)
    assert ci_owner._reusable_candidate_run("example/dotfiles", "a" * 40, "e" * 40) == (runs[0][0], False)


def test_develop_reuses_the_second_lane_after_a_late_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """先の統合が、後の候補のCIの開始より遅れてpushされる順序を、実際のGitの履歴で確かめる。  pyfltr: allow-comment"""
    repository = init_repository(tmp_path / "repository")
    oids = []
    for name in ("base", "first lane", "second lane"):
        (repository / "tracked").write_text(name, encoding="utf-8")
        commit_all(repository, name)
        oids.append(run_git(repository, "rev-parse", "HEAD").stdout.strip())
    base, first, second = oids
    run_git(repository, "update-ref", "refs/remotes/origin/develop", base)
    monkeypatch.chdir(repository)
    monkeypatch.setenv("BEFORE_SHA", "0" * 40)
    recorded = ci_owner.ci_scope.compare_base("push", second, "refs/heads/ci-candidate/aaaaaaaaaaaa")
    assert recorded == base
    run = {"id": 1, "run_attempt": 1, "run_started_at": "", "html_url": "https://example.org/actions/runs/1"}
    jobs = [{"name": "python-lint-other (3.15)", "steps": _lint_steps(recorded)}]
    monkeypatch.setattr(ci_owner, "_successful_runs", lambda *_args: [(run, jobs)])
    monkeypatch.setattr(ci_owner, "_has_required_checks", lambda *_args, **_kwargs: True)
    output = _owner_input(tmp_path, monkeypatch, second)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/develop")
    monkeypatch.setenv("BEFORE_SHA", first)
    ci_owner.main()
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert (values["owns"], values["lint"], values["lint_base"]) == ("false", "true", first)


def _lint_steps(base: str) -> list[dict[str, str]]:
    names = ("Python 3.15 pytest以外の検査", "性能回帰の旧版対照と基点比較", f"共通CI比較元: {base} (attempt 1)")
    return [{"name": name, "conclusion": "success"} for name in names]
