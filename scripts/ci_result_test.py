import http.client
import io
import itertools
import json
import re
from pathlib import Path
from typing import Any

import ci_candidate
import ci_owner
import ci_result
import merge_queue_verify
import pytest
import yaml
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git

_WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
_FLAGS = {"rust-lint": "RUST", "browser-e2e-shards": "BROWSER", "interleaving": "INTERLEAVINGS"}


def _workflow(name: str) -> dict[str, Any]:
    return yaml.load((_WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_required_result_accepts_only_unselected_skips(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    jobs = _workflow("common-checks.yaml")["jobs"]["required"]["needs"]
    assert set(_FLAGS) <= set(jobs)
    monkeypatch.setenv("SCOPE_REASON", "変更領域: 文書")
    for rust, browser, interleavings in itertools.product(["true", "false", ""], ["true", "false", ""], ["", "git-sync"]):
        monkeypatch.setenv("RUST", rust)
        monkeypatch.setenv("BROWSER", browser)
        monkeypatch.setenv("INTERLEAVINGS", interleavings)
        unselected = {
            name
            for name, off in {
                "rust-lint": rust == "false",
                "browser-e2e-shards": browser == "false",
                "interleaving": interleavings == "",
                "candidate-scope": True,
            }.items()
            if off
        }
        base = {name: "skipped" if name in unselected else "success" for name in jobs}
        for job, result in itertools.product(jobs, ["success", "failure", "cancelled", "skipped", None]):
            needs = {name: {"result": value} for name, value in {**base, job: result}.items()}
            monkeypatch.setenv("NEEDS", json.dumps(needs))
            expected = result == "success" or (result == "skipped" and job in unselected)
            assert ci_result.main() == (0 if expected else 1), (job, result, unselected)
            out = capsys.readouterr().out
            assert (f"{job}={result}" in out and "うっかり防止" in out) == (not expected)
    monkeypatch.setenv("NEEDS", "{}")
    assert ci_result.main() == 1


def test_develop_reuse_compares_the_base_used_by_candidate_checks() -> None:
    entry = _workflow("ci.yaml")["jobs"]
    owner = entry["common-ci-owner"]
    owner_step = next(step for step in owner["steps"] if step.get("id") == "owner")
    scope_step = next(step for step in owner["steps"] if step.get("id") == "scope")
    assert owner_step["env"]["BEFORE_SHA"] == scope_step["env"]["BEFORE_SHA"] == "${{ github.event.before }}"
    assert owner["outputs"]["compare_base"] == "${{ steps.scope.outputs.compare_base }}"
    outputs = "${{{{ needs.common-ci-owner.outputs.{} }}}}"
    assert entry["common-checks"]["with"]["compare_base"] == outputs.format("compare_base")
    assert entry["compare-base-lint"]["with"]["compare_base"] == outputs.format("lint_base")
    base = "${{ inputs.compare_base }}"
    common = _workflow("common-checks.yaml")["jobs"]
    assert common["python-lint"]["with"]["compare_base"] == (
        "${{ inputs.compare_base || needs.candidate-scope.outputs.compare_base }}"
    )
    # 統合候補の比較元と総当たり試験は、`common-ci-owner`と同じ方法で決める。 pyfltr: allow-comment(連動先)
    scope = common["candidate-scope"]
    assert scope["outputs"]["compare_base"] == owner["outputs"]["compare_base"]
    assert scope["outputs"]["interleavings"] == owner["outputs"]["interleavings"]
    for name in ("scope", "interleavings"):
        ours, theirs = (next(step for step in job["steps"] if step.get("id") == name) for job in (scope, owner))
        assert ours["run"].replace("refs/remotes/origin/develop", '"$BASE"') == theirs["run"]

    steps = _workflow("python-lint.yaml")["jobs"]["python-lint-other"]["steps"]
    lint = next(step for step in steps if step.get("id") == "pyfltr")
    perf = next(step for step in steps if step.get("id") == "perf")
    assert lint["env"]["CLAUDE_SETTINGS_BASE"] == perf["env"]["AGENT_TOOLKIT_PERF_BASE"] == base
    marker = next(step for step in steps if step.get("name", "").startswith("共通CI比較元: "))
    assert marker["name"] == f"共通CI比較元: {base} (attempt ${{{{ github.run_attempt }}}})"
    assert steps.index(lint) < steps.index(perf) < steps.index(marker)


def test_owner_reads_the_names_shown_by_the_workflows() -> None:
    entry = _workflow("ci.yaml")["jobs"]
    owner = entry["common-ci-owner"]
    assert owner["name"] == ci_owner._OWNER_JOB
    assert f"{entry['common-checks']['name']} / " == ci_owner._COMMON_CHECKS_PREFIX
    (scope,) = [step for step in owner["steps"] if step.get("name", "").startswith(ci_owner._ALL_CHECKS_STEP_PREFIX)]
    selected = "steps.scope.outputs.rust == 'true' && steps.scope.outputs.browser == 'true' && env.PLATFORM != 'false'"
    assert scope["if"] == f"steps.owner.outputs.owns == 'true' && {selected}"
    declaration = scope["name"].removeprefix(ci_owner._ALL_CHECKS_STEP_PREFIX)
    assert declaration == (
        "${{ steps.interleavings.outputs.names == '' && ' interleaving' || '' }}"
        "${{ env.REQUIRED == 'false' && ' required' || '' }}"
        "${{ !startsWith(github.ref, 'refs/heads/ci-candidate/') && ' candidate-scope' || '' }}"
    )
    # 名前を書き足さないと、そのジョブを飛ばしたrunの結果が再利用されず、
    # `develop`と`master`へのプッシュのたびに全部のジョブが動く。
    # Rust・ブラウザー・Windowsなどのジョブは、このステップが動くrunでは飛ばない。 pyfltr: allow-comment(判断の理由)
    always = {
        "inputs.rust != 'false'",
        "inputs.browser != 'false'",
        "inputs.platform != 'false'",
        "${{ !failure() && !cancelled() }}",
    }
    conditional = {
        job.get("name", key)
        for key, job in _workflow("common-checks.yaml")["jobs"].items()
        if "if" in job and job["if"] not in always
    }
    assert set(re.findall(r"&& ' ([^']+)' ", declaration)) == conditional, "ci.yamlのステップの「飛ばすjob:」に書く名前を直す"


def test_only_lane_branches_skip_platform_jobs() -> None:
    entry = _workflow("ci.yaml")["jobs"]
    owner = entry["common-ci-owner"]
    assert owner["env"]["PLATFORM"] == (
        "${{ !(github.event_name == 'push' && startsWith(github.ref, 'refs/heads/" + ci_candidate.LANE_PREFIX + "')) }}"
    )
    assert owner["outputs"]["platform"] == "${{ env.PLATFORM }}"
    assert entry["common-checks"]["with"]["platform"] == "${{ needs.common-ci-owner.outputs.platform }}"


@pytest.mark.parametrize(("total", "complete"), [(3, True), (4, False)])
def test_truncated_list_is_not_used_as_evidence(monkeypatch: pytest.MonkeyPatch, total: int, complete: bool) -> None:
    api = "https://api.example.org"
    pages = {f"{api}/jobs": ([1, 2], f'<{api}/jobs?page=2>; rel="next"'), f"{api}/jobs?page=2": ([3], "")}

    class Response(io.BytesIO):
        def __init__(self, body: bytes, link: str) -> None:
            super().__init__(body)
            self.headers = {"Link": link}

    def urlopen(request: Any, **_kwargs: object) -> Response:
        items, link = pages[request.full_url]
        return Response(json.dumps({"total_count": total, "jobs": items}).encode(), link)

    monkeypatch.setenv("GITHUB_API_URL", api)
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(ci_owner.urllib.request, "urlopen", urlopen)
    if complete:
        assert list(ci_owner._paginated("jobs", "jobs")) == [1, 2, 3]
    else:
        with pytest.raises(ValueError, match="一部を取得できない"):
            list(ci_owner._paginated("jobs", "jobs"))


def _job(name: str, conclusion: str | None = "success", steps: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "steps": [{"name": step, "conclusion": result} for step, result in (steps or {}).items()],
    }


def _complete_jobs() -> dict[str, dict[str, Any]]:
    jobs = [
        _job("common-ci-owner", steps={f"{ci_owner._ALL_CHECKS_STEP_PREFIX} interleaving": "success"}),
        _job("common-checks / required / result"),
        _job("common-checks / python-lint / python-lint-other (3.15)", steps=_lint_steps("c" * 40)),
        _job("common-checks / 後から足した検査"),
        _job("common-checks / interleaving", "skipped"),
        _job("statusline-build (${{ matrix.os }})", "skipped"),
        _job("plugin-version"),
    ]
    return {job["name"]: job for job in jobs}


@pytest.mark.parametrize(
    ("evidence", "reuses"),
    [
        ("complete", True),
        ("built", True),
        ("plugin-failed", False),
        ("plugin-running", False),
        ("plugin-skipped", False),
        ("plugin-missing", False),
        ("all-ran", True),
        ("scope-narrowed", False),
        ("scope-unrecorded", False),
        ("scope-duplicated", False),
        ("result-skipped", False),
        ("undeclared-skip", False),
        ("declared-check-missing", False),
        ("only-skips", False),
        ("check-cancelled", False),
        ("check-running", False),
        ("call-skipped", False),
        ("check-failed", False),
        ("check-neutral", False),
        ("build-failed", False),
    ],
)
def test_master_reuses_only_a_run_that_ran_every_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: str, reuses: bool
) -> None:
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
    jobs = _complete_jobs()
    owner, step, check = "common-ci-owner", ci_owner._ALL_CHECKS_STEP_PREFIX, "common-checks / 後から足した検査"
    build = "statusline-build (${{ matrix.os }})"
    changes: dict[str, list[dict[str, Any]]] = {
        "built": [_job(build)],
        "plugin-failed": [_job("plugin-version", "failure")],
        "plugin-running": [_job("plugin-version", None)],
        "plugin-skipped": [_job("plugin-version", "skipped")],
        "all-ran": [_job(owner, steps={step: "success"}), _job("common-checks / interleaving")],
        "scope-narrowed": [_job(owner, steps={f"{step} interleaving": "skipped"})],
        "scope-unrecorded": [_job(owner)],
        "scope-duplicated": [_job(owner, steps={f"{step} interleaving": "success", step: "success"})],
        "result-skipped": [_job("common-checks / required", "skipped")],
        "undeclared-skip": [_job(check, "skipped")],
        "check-failed": [_job(check, "failure")],
        "check-neutral": [_job(check, "neutral")],
        "check-cancelled": [_job(check, "cancelled")],
        "check-running": [_job(check, None)],
        "build-failed": [_job(build, "failure")],
    }
    jobs |= {job["name"]: job for job in changes.get(evidence, [])}
    if evidence.endswith("-missing"):
        del jobs["plugin-version" if evidence == "plugin-missing" else "common-checks / interleaving"]
    listed = list(jobs.values())
    if evidence == "only-skips":
        kept = {"common-checks / interleaving"}
        listed = [job for job in listed if job["name"] in kept or not job["name"].startswith("common-checks / ")]
    elif evidence == "call-skipped":
        listed = [job for job in listed if not job["name"].startswith("common-checks / ")] + [_job("common-checks", "skipped")]

    def pages(path: str, key: str) -> list[dict[str, Any]]:
        if key == "workflow_runs":
            assert path.startswith(f"repos/{project}/actions/workflows/ci.yaml/runs?event=push&")
            assert f"head_sha={second}" in path
            return [run]
        assert path == f"repos/{project}/actions/runs/21/attempts/2/jobs?per_page=100"
        return listed

    monkeypatch.setattr(ci_owner, "_paginated", pages)
    monkeypatch.setattr(ci_owner, "_second_parent_for_reuse", lambda _sha: second)
    output = _owner_input(tmp_path, monkeypatch, "master-sha")
    ci_owner.main()
    assert output.read_text(encoding="utf-8").splitlines()[0] == f"owns={str(not reuses).lower()}"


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
        "narrowed-scope",
        "unexpected-skip",
        "failed-lint-job",
        "empty-base",
        "different-base",
        "missing-marker",
        "conflicting-marker",
        "wrong-attempt",
        "rerun-failed-jobs",
        "unexecuted-marker",
    ],
)
def test_develop_reuses_the_candidate_run_of_the_same_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], candidate: str
) -> None:
    project, sha = "example/dotfiles", "a" * 40
    base = "c" * 40
    run = {
        "id": 31,
        "run_attempt": 2 if candidate == "rerun-failed-jobs" else 1,
        "status": "completed",
        "conclusion": "failure" if candidate == "failure" else "success",
        "head_sha": "b" * 40 if candidate == "other-sha" else sha,
        "head_branch": "feature/x" if candidate == "other-branch" else "ci-candidate/aaaaaaaaaaaa",
        "event": "push",
        "head_repository": {"full_name": "fork/dotfiles" if candidate == "other-repository" else project},
        "html_url": "https://example.org/actions/runs/31",
    }
    jobs = _complete_jobs()
    jobs["plugin-version"] = _job("plugin-version", "skipped")
    del jobs["common-checks / required / result"]
    jobs["common-checks / required"] = _job("common-checks / required", "skipped")
    scope = f"{ci_owner._ALL_CHECKS_STEP_PREFIX} interleaving required"
    jobs["common-ci-owner"] = _job("common-ci-owner", steps={scope: "skipped" if candidate == "narrowed-scope" else "success"})
    if candidate == "failed-common-job":
        jobs["common-checks / 後から足した検査"]["conclusion"] = "failure"
    elif candidate == "unexpected-skip":
        jobs["common-checks / 後から足した検査"]["conclusion"] = "skipped"
    lint = jobs["common-checks / python-lint / python-lint-other (3.15)"]
    marker = {"different-base": "d" * 40}.get(candidate, base)
    lint["steps"] = [
        {"name": name, "conclusion": "skipped" if candidate == "unexecuted-marker" else "success"}
        for name in ([] if candidate == "missing-marker" else _lint_steps(marker, 2 if candidate == "wrong-attempt" else 1))
    ]
    if candidate == "conflicting-marker":
        lint["steps"].append({"name": f"共通CI比較元: {'d' * 40} (attempt 1)", "conclusion": "success"})
    elif candidate == "failed-lint-job":
        lint["conclusion"] = "failure"

    def pages(path: str, key: str) -> list[dict[str, Any]]:
        if key == "workflow_runs":
            assert f"head_sha={sha}" in path
            return [] if candidate == "absent" else [run]
        assert path == f"repos/{project}/actions/runs/31/attempts/{run['run_attempt']}/jobs?per_page=100"
        return list(jobs.values())

    monkeypatch.setattr(ci_owner, "_paginated", pages)
    monkeypatch.setattr(ci_owner.ci_scope, "compare_base", lambda _event, _sha: "" if candidate == "empty-base" else base)
    output = _owner_input(tmp_path, monkeypatch, sha)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/develop")
    ci_owner.main()
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    reused = candidate in {"success", "different-base", "rerun-failed-jobs"}
    assert values["owns"] == str(not reused).lower()
    assert values["lint_base"] == (base if candidate == "different-base" else "")
    if reused:
        assert "統合候補のCI https://example.org/actions/runs/31" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("case", "reuses"),
    [
        ("develop-ran-all", True),
        ("candidate-ran-all", True),
        ("other-line", False),
        ("other-file", False),
        ("release-changed-code", False),
        ("develop-failed", False),
        ("similar-branch", False),
        ("develop-reused-nothing", False),
        ("release-failed", False),
        ("same-tree", True),
        ("same-tree-release-failed", False),
        ("same-tree-release-changed-code", True),
    ],
)
def test_develop_reuses_both_parents_only_when_a_release_changed_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, reuses: bool
) -> None:
    repository = init_repository(tmp_path / "repository", initial_branch="develop")
    monkeypatch.chdir(repository)
    manifest = repository / "agent-toolkit/plugin.json"
    manifest.parent.mkdir()

    def commit(message: str, *, version: str | None = None, description: str = "説明", code: str | None = None) -> str:
        if version is not None:
            text = f'{{\n  "name": "a",\n  "version": "{version}",\n  "description": "{description}"\n}}\n'
            manifest.write_text(text, encoding="utf-8")
        if code is not None:
            (repository / "code.py").write_text(code, encoding="utf-8")
        commit_all(repository, message)
        return run_git(repository, "rev-parse", "HEAD").stdout.strip()

    def merge(source: str) -> None:
        run_git(repository, "merge", "--no-ff", "--no-commit", source)

    commit("base", version="1.0.0", code="1\n")
    run_git(repository, "branch", "master")
    commit("next", code="2\n")
    run_git(repository, "switch", "-c", "release/1")
    release = commit("bump", version="1.1.0", code="3\n" if case.endswith("release-changed-code") else None)
    run_git(repository, "switch", "master")
    merge("release/1")
    commit("merge the pull request")
    run_git(repository, "switch", "develop")
    if case.startswith("same-tree"):
        first = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    else:
        (repository / "later.py").write_text("後から入った変更\n", encoding="utf-8")
        first = commit("later")
    merge("master")
    if case == "other-line":
        merged = commit("merge", version="1.1.0", description="書き換え")
    else:
        merged = commit("merge", code="4\n" if case == "other-file" else None)

    everything = list(_complete_jobs().values())
    reused = [_job("common-ci-owner"), _job("common-checks", "skipped")]
    branch = "develop-old" if case == "similar-branch" else "develop"
    found = {
        (first, "develop"): [(branch, everything if case == "develop-ran-all" else reused)],
        (first, "ci-candidate/"): [("ci-candidate/a", everything)],
        (release, "release/"): [("release/1", everything)],
    }
    missing = {
        "develop-failed": (first, "develop"),
        "develop-reused-nothing": (first, "ci-candidate/"),
        "develop-ran-all": (first, "ci-candidate/"),
        "release-failed": (release, "release/"),
        "same-tree-release-failed": (release, "release/"),
    }
    if case.startswith("same-tree"):
        found = {key: runs for key, runs in found.items() if key[0] != first}
    found.pop(missing.get(case, ("", "")), None)

    def runs(_repository: str, sha: str, prefix: str) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        return [({"head_branch": name, "html_url": f"{prefix}{sha}"}, jobs) for name, jobs in found.get((sha, prefix), [])]

    monkeypatch.setattr(ci_owner, "_successful_runs", runs)
    monkeypatch.setattr(ci_owner.ci_scope, "compare_base", lambda _event, _sha: first)
    output = _owner_input(tmp_path, monkeypatch, merged)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/develop")
    ci_owner.main()
    assert output.read_text(encoding="utf-8").splitlines() == [f"owns={str(not reuses).lower()}", "lint_base="]


@pytest.mark.parametrize(
    ("case", "reuses"),
    [
        ("carried", True),
        ("next-release", True),
        ("lane-passed", True),
        ("candidate-has-release", True),
        ("candidate-failed", False),
        ("release-failed", False),
        ("other-file", False),
        ("unverified-version", False),
    ],
)
def test_develop_reuses_the_candidate_joined_with_a_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, reuses: bool
) -> None:
    repository = init_repository(tmp_path / "repository", initial_branch="develop")
    monkeypatch.chdir(repository)
    manifest = repository / "agent-toolkit/plugin.json"
    manifest.parent.mkdir()

    def commit(message: str, *, version: str | None = None, code: str | None = None) -> str:
        if version is not None:
            manifest.write_text(f'{{\n  "version": "{version}",\n  "name": "a"\n}}\n', encoding="utf-8")
        if code is not None:
            (repository / f"{message}.py").write_text(code, encoding="utf-8")
        return commit_all(repository, message)

    def release(version: str) -> str:
        """`develop`からリリースブランチを切り、`master`を経て`develop`へ戻す。 pyfltr: allow-comment(判断の理由)"""
        run_git(repository, "switch", "--quiet", "-c", f"release/{version}")
        head = commit(version, version=version)
        run_git(repository, "switch", "--quiet", "master")
        run_git(repository, "merge", "--quiet", "--no-ff", "--no-edit", f"release/{version}")
        run_git(repository, "switch", "--quiet", "develop")
        return head

    base = commit("base", version="1.0.0")
    run_git(repository, "branch", "master")
    released = release("1.1.0")
    run_git(repository, "switch", "--quiet", "--detach", base)
    if case == "candidate-has-release":
        run_git(repository, "merge", "--quiet", "--no-edit", "master")
    verified = candidate = commit("candidate", code="1\n")
    if case == "lane-passed":
        run_git(repository, "switch", "--quiet", "--detach", base)
        run_git(repository, "merge", "--quiet", "--no-ff", "--no-edit", verified)
        candidate = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    run_git(repository, "switch", "--quiet", "develop")
    run_git(repository, "merge", "--no-ff", "--no-commit", "master")
    tip = commit(
        "back",
        code="2\n" if case == "other-file" else None,
        version="1.2.0" if case == "unverified-version" else None,
    )
    run_git(repository, "merge", "--quiet", "--no-ff", "--no-edit", candidate)
    sha = joined = run_git(repository, "rev-parse", "HEAD").stdout.strip()

    everything = list(_complete_jobs().values())
    everything[2] = _job("lint", steps=_lint_steps(base))
    found = {(verified, "ci-candidate/"): everything, (released, "release/"): everything}
    if case == "next-release":
        found[(release("1.2.0"), "release/")] = everything
        run_git(repository, "merge", "--quiet", "--no-ff", "--no-edit", "master")
        sha = run_git(repository, "rev-parse", "HEAD").stdout.strip()
        tip = joined
        found[(joined, "develop")] = [_job("common-ci-owner"), _job("common-checks", "skipped")]
    found.pop(
        {"candidate-failed": (candidate, "ci-candidate/"), "release-failed": (released, "release/")}.get(case, ("", "")), None
    )

    def runs(_repository: str, oid: str, prefix: str) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        jobs = found.get((oid, prefix))
        run = {"head_branch": "develop", "html_url": f"{prefix}{oid}", "run_attempt": 1}
        return [] if jobs is None else [(run, jobs)]

    monkeypatch.setattr(ci_owner, "_successful_runs", runs)
    monkeypatch.setattr(ci_owner.ci_scope, "compare_base", lambda _event, _sha: tip)
    output = _owner_input(tmp_path, monkeypatch, sha)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/develop")
    ci_owner.main()
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert values["owns"] == str(not reuses).lower()


@pytest.mark.parametrize(
    ("case", "reuses"),
    [
        ("same-content", True),
        ("two-lanes", False),
        ("lane-behind", False),
        ("reduced", False),
        ("failed", False),
        ("running", False),
        ("other-base", False),
        ("unavailable", False),
        ("cut-off", False),
    ],
)
def test_queue_uses_the_full_ci_of_a_lane_with_the_same_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, reuses: bool
) -> None:
    repository = init_repository(tmp_path / "repository", initial_branch="develop")
    monkeypatch.chdir(repository)

    def commit(name: str) -> str:
        (repository / f"{name}.py").write_text("1\n", encoding="utf-8")
        return commit_all(repository, name)

    fork = commit("fork")
    develop = commit("develop")
    lanes = []
    for name in ("lane", "other") if case == "two-lanes" else ("lane",):
        run_git(repository, "switch", "--quiet", "--detach", fork if case == "lane-behind" else develop)
        lanes.append(commit(name))
    run_git(repository, "switch", "--quiet", "--detach", develop)
    for lane in lanes:
        run_git(repository, "merge", "--quiet", "--no-ff", "--no-edit", lane)
    candidate = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    run_git(repository, "remote", "add", "origin", str(repository))

    jobs = _complete_jobs() | {"lint": _job("lint", steps=_lint_steps(fork if case == "other-base" else develop))}
    del jobs["common-checks / python-lint / python-lint-other (3.15)"]
    run = {
        "id": 1,
        "run_attempt": 1,
        "head_branch": "ci-lane/a" if case == "reduced" else "ci-candidate/a",
        "event": "push",
        "head_repository": {"full_name": "example/dotfiles"},
        "status": "in_progress" if case == "running" else "completed",
        "conclusion": {"running": None, "failed": "failure"}.get(case, "success"),
        "html_url": "https://example.org/lane",
    }

    def pages(path: str, key: str) -> list[dict[str, Any]]:
        if case == "unavailable":
            raise OSError("照会できない")
        if case == "cut-off":
            raise http.client.IncompleteRead(b"{")
        if key == "jobs":
            return list(jobs.values())
        return [{**run, "head_sha": lane} for lane in lanes if lane in path]

    started: list[str] = []
    monkeypatch.setattr(ci_owner, "_paginated", pages)
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_missing_released", lambda _candidate: None)
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda *_args: None)
    monkeypatch.setattr(ci_candidate, "verify", lambda *_args, **_kwargs: started.append("ci") or 0)
    monkeypatch.setattr(merge_queue_verify, "_failed_local_check", lambda *_args: False)
    monkeypatch.setattr(merge_queue_verify.pyfltr_precommit, "main", lambda _argv: 0)
    assert merge_queue_verify.main([candidate]) == merge_queue_verify.PASSED
    assert started == ([] if reuses else ["ci"])

    output = _owner_input(tmp_path, monkeypatch, candidate)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/develop")
    monkeypatch.setattr(ci_owner.ci_scope, "compare_base", lambda _event, _sha: develop)
    ci_owner.main()
    owned = output.read_text(encoding="utf-8").splitlines()
    if reuses:
        assert owned == ["owns=false", "lint_base="]
    if case in ("unavailable", "cut-off"):
        assert owned[0] == "owns=true"


def test_develop_prefers_the_candidate_run_with_the_same_base(monkeypatch: pytest.MonkeyPatch) -> None:
    bases = {1: "d" * 40, 2: "c" * 40}
    runs = [
        (
            {"id": number, "run_attempt": 1},
            [_job("lint", steps=_lint_steps(base))],
        )
        for number, base in bases.items()
    ]
    monkeypatch.setattr(ci_owner, "_successful_runs", lambda *_args: runs)
    monkeypatch.setattr(ci_owner, "_ran_all_checks", lambda *_args, **_kwargs: True)
    assert ci_owner._reusable_candidate_run("example/dotfiles", "a" * 40, "c" * 40) == (runs[1][0], True)
    assert ci_owner._reusable_candidate_run("example/dotfiles", "a" * 40, "e" * 40) == (runs[0][0], False)


def test_develop_reuses_the_second_lane_after_a_late_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    run = {"id": 1, "run_attempt": 1, "html_url": "https://example.org/actions/runs/1"}
    jobs = [_job("lint", steps=_lint_steps(recorded))]
    monkeypatch.setattr(ci_owner, "_successful_runs", lambda *_args: [(run, jobs)])
    monkeypatch.setattr(ci_owner, "_ran_all_checks", lambda *_args, **_kwargs: True)
    output = _owner_input(tmp_path, monkeypatch, second)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/develop")
    monkeypatch.setenv("BEFORE_SHA", first)
    ci_owner.main()
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert (values["owns"], values["lint_base"]) == ("false", first)


def _lint_steps(base: str, attempt: int = 1) -> dict[str, str]:
    return {"Python 3.15 pytest以外の検査": "success", f"共通CI比較元: {base} (attempt {attempt})": "success"}


@pytest.mark.parametrize(
    ("branch", "change", "owns"),
    [
        ("develop", "docs/guide.md", False),
        ("develop", ".claude/skills/develop-dotfiles/references/merge-queue.md", False),
        ("develop", "agent-toolkit/skills/delegate/roles/exec.subagent.md", True),
        ("develop", ".github/README.md", True),
        ("develop", "rust/README.md", True),
        ("develop", "docs/windows.md", True),
        ("develop", "pyproject.toml", True),
        ("develop", "rename", True),
        ("develop", "missing", True),
        ("master", "docs/guide.md", True),
        ("release/test", "docs/guide.md", True),
    ],
)
def test_only_develop_skips_common_checks_for_documentation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str, change: str, *, owns: bool
) -> None:
    repo = init_repository(tmp_path / "repo")
    monkeypatch.chdir(repo)
    code = repo / "mod.py"
    code.write_text("pass\n", encoding="utf-8")
    commit_all(repo, "initial")
    before = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "README.md").write_text("# title\n", encoding="utf-8")
    if change == "rename":
        code.rename(repo / "mod.md")
    elif change != "missing":
        path = repo / change
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# updated\n", encoding="utf-8")
    commit_all(repo, "update")
    sha = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    output = _owner_input(tmp_path, monkeypatch, sha)
    monkeypatch.setenv("GITHUB_REF", f"refs/heads/{branch}")
    monkeypatch.setenv("BEFORE_SHA", "1" * 40 if change == "missing" else before)
    monkeypatch.setattr(ci_owner, "_paginated", lambda *_args: [])
    ci_owner.main()
    assert output.read_text(encoding="utf-8") == f"owns={str(owns).lower()}\nlint_base=\n"
