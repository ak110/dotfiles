import hashlib
import json
import subprocess
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import commit_ci, wait_ci_forge
from agent_toolkit._atk.wait_ci_records import JobRecord
from agent_toolkit._atk.wi import merge_verification
from agent_toolkit._common import process_tree
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import _main
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes, _write_awi_file

_COMMIT = "a" * 40
_REPO = "github.com/example/test"


def _body(evidence=None):
    extra = f"merge_local_verification: {json.dumps(str(evidence))}\n" if evidence is not None else ""
    return f"---\ntarget_repo: {_REPO}\nmerge_branch: fix/demo\n{extra}---\n\n# 項目\n"


@pytest.mark.parametrize(
    ("runs", "jobs", "allowed"),
    [
        ([(1, _COMMIT, "completed", "success")], [{"name": "test", "conclusion": "success"}], True),
        ([(1, "b" * 40, "completed", "success")], [{"name": "test", "conclusion": "success"}], False),
        ([(1, _COMMIT, "completed", "cancelled")], [], False),
        ([(1, _COMMIT, "in_progress", None)], [], False),
        ([(1, _COMMIT, "completed", "failure")], [], False),
        ([], [], False),
    ],
)
def test_ci_success_requires_exact_oid_and_execution(monkeypatch, runs, jobs, allowed):
    def list_for(forge, repository, ref, _timeout):
        assert (forge, repository, ref) == ("github", _REPO, "fix/demo")
        return lambda sha: (
            [
                {
                    "databaseId": ident,
                    "headSha": oid,
                    "status": status,
                    "conclusion": conclusion,
                    "event": "push",
                    "workflowName": "CI",
                }
                for ident, oid, status, conclusion in runs
            ]
            if sha == _COMMIT
            else []
        )

    monkeypatch.setattr(commit_ci, "run_list_fn", list_for)
    monkeypatch.setattr(wait_ci_forge, "gh_job_list", lambda *_args: jobs)
    monkeypatch.setattr(wait_ci_forge, "github_ci_configured", lambda *_args: True)
    monkeypatch.setattr(merge_verification, "_github_workflows", lambda *_args: [])
    if allowed:
        assert merge_verification.check(_body(), head=_COMMIT).message.startswith(f"対象OID {_COMMIT} のプッシュ時のCI成功")
    else:
        with pytest.raises(ActionableError) as failure:
            merge_verification.check(_body(), head=_COMMIT)
        if runs and runs[0][2:] == ("completed", "failure"):
            assert "atk wi hold" not in failure.value.next_action


@pytest.mark.parametrize("configured", [False, True])
def test_equivalent_evidence_is_only_for_proven_non_ci_target(tmp_path, monkeypatch, configured):
    monkeypatch.setattr(commit_ci, "run_list_fn", lambda *_args: lambda _sha: [])
    monkeypatch.setattr(wait_ci_forge, "github_ci_configured", lambda *_args: configured)
    monkeypatch.setattr(merge_verification, "_github_workflows", lambda *_args: [])
    report = tmp_path / "verify.out"
    report.write_text("検証の出力", encoding="utf-8")
    evidence = tmp_path / "verified.json"
    review = tmp_path / "review.md"
    values = {
        "target_repo": _REPO,
        "commit": _COMMIT,
        "argv": ["make", "test"],
        "exit_code": 0,
        "output": str(report),
        "review": str(review),
    }
    _write_evidence(evidence, review, values)
    if configured:
        with pytest.raises(ActionableError, match="CIが未確認"):
            merge_verification.check(_body(evidence), head=_COMMIT)
    else:
        assert merge_verification.check(_body(evidence), head=_COMMIT).message.startswith("CI非対象")
        for changes in ({"commit": "b" * 40}, {"argv": ["true"]}, {"exit_code": False}):
            _write_evidence(evidence, review, {**values, **changes})
            with pytest.raises(ActionableError, match="同等の検証記録"):
                merge_verification.check(_body(evidence), head=_COMMIT)
        _write_evidence(evidence, review, values)
        report.write_text("\n", encoding="utf-8")
        with pytest.raises(ActionableError, match="同等の検証記録"):
            merge_verification.check(_body(evidence), head=_COMMIT)
        report.write_text("検証の出力", encoding="utf-8")
        evidence.write_text(evidence.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with pytest.raises(ActionableError, match="独立コンテキストレビューで"):
            merge_verification.check(_body(evidence), head=_COMMIT)


def test_verify_merge_reads_the_registered_checkout_from_elsewhere(tmp_path, monkeypatch, capsys):
    tree = git_repository.init_repository(
        tmp_path / "target",
        origin=f"https://{_REPO}.git",
        files={".github/workflows/ci.yml": "name: CI\non: {push: {branches: [develop]}}\n"},
        commit_message="CI",
    )
    head = git_repository.git_output(tree, "rev-parse", "HEAD")
    name = "20261123-175351-001.md"
    path = _write_awi_file(_setup_notes(tmp_path), name, target_repo=_REPO)
    path.write_text(
        path.read_text(encoding="utf-8").replace("type: awi", "type: awi\nmerge_branch: fix/demo\ntarget_branch: develop"),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({_REPO: {"edit": "allow", "path": str(tree)}}))
    monkeypatch.setattr(commit_ci, "run_list_fn", lambda *_args: lambda _sha: [])
    monkeypatch.setattr(wait_ci_forge, "github_ci_configured", lambda *_args: True)
    args = ("wi", "verify-merge", name, "--head", head)
    assert _main(tmp_path, *args) == 0
    assert "develop" in capsys.readouterr().out
    git_repository.run_git(tree, "remote", "set-url", "origin", "https://github.com/example/other.git")
    assert _main(tmp_path, *args) == 1
    diagnostic = capsys.readouterr().err
    assert _REPO in diagnostic and "作業ツリー" in diagnostic
    assert str(tree) in diagnostic and "origin" in diagnostic and "atk config repos list" in diagnostic


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.CalledProcessError(128, ["git", "show", "private-arg"], stderr=b"fatal: missing tree token=private-value"),
        subprocess.CalledProcessError(128, ["git", "show", "private-arg"], stderr=b"  "),
        subprocess.TimeoutExpired(["git", "show", "private-arg"], 30),
    ],
)
def test_workflow_warning_keeps_git_diagnosis_without_arguments_or_credentials(monkeypatch, capsys, failure):
    def fail(_repository):
        raise failure

    monkeypatch.setattr(commit_ci, "run_list_fn", lambda *_args: lambda _sha: [])
    monkeypatch.setattr(wait_ci_forge, "github_ci_configured", lambda *_args: True)
    monkeypatch.setattr(merge_verification, "_github_worktree", fail)
    with pytest.raises(merge_verification.PendingCiError):
        merge_verification.check(_body().replace(_REPO, f"https://user:private-password@{_REPO}"), head=_COMMIT)
    warning = capsys.readouterr().err
    assert _REPO in warning and warning.count(_COMMIT) == 1
    assert "private-" not in warning
    if isinstance(failure, subprocess.CalledProcessError):
        assert warning.count("128") == 1
        if failure.stderr.strip():
            assert warning.count("fatal: missing tree") == 1
    assert warning.index("取得") < warning.index("定義") < warning.index("再実行")


def _write_evidence(evidence, review, values):
    raw = json.dumps(values).encode("utf-8")
    evidence.write_bytes(raw)
    review.write_text(
        f"状態: completed\nレビューHEAD: {_COMMIT}\n未解決の指摘数: 0\n"
        f"同等検証記録SHA-256: {hashlib.sha256(raw).hexdigest()}\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("workflow", "jobs", "allowed"),
    [
        ("Documentation", [{"name": "docs", "conclusion": "success"}], False),
        ("CI", [{"name": "owner", "conclusion": "success"}, {"name": "test", "conclusion": "skipped"}], False),
        ("CI", [{"name": "test", "conclusion": "success"}], True),
    ],
)
def test_does_not_count_unrelated_or_skipped_ci(monkeypatch, workflow, jobs, allowed):
    run = {
        "databaseId": 1,
        "headSha": _COMMIT,
        "status": "completed",
        "conclusion": "success",
        "event": "push",
        "workflowName": workflow,
    }
    monkeypatch.setattr(commit_ci, "run_list_fn", lambda *_args: lambda _sha: [run])
    monkeypatch.setattr(wait_ci_forge, "gh_job_list", lambda *_args: jobs)
    monkeypatch.setattr(wait_ci_forge, "github_ci_configured", lambda *_args: True)
    monkeypatch.setattr(merge_verification, "_github_workflows", lambda *_args: [])
    if allowed:
        assert merge_verification.check(_body(), head=_COMMIT).message.startswith(f"対象OID {_COMMIT} のプッシュ時のCI成功")
    else:
        with pytest.raises(ActionableError):
            merge_verification.check(_body(), head=_COMMIT)


def _job(name: str, conclusion: str, *, allowed: bool = False) -> JobRecord:
    return {
        "name": name,
        "conclusion": conclusion,
        "allowFailure": allowed,
        "databaseId": 1,
        "url": "",
        "status": "completed",
    }


def test_skips_are_allowed_only_for_non_test_jobs():
    jobs = [
        _job(name, "success")
        for name in ("pytest (3.15)", "pytest-toolkit (3.15)", *(f"pytest-toolkit (3.15, {i}/3)" for i in range(1, 4)))
    ]
    jobs.append(_job("plugin-version", "skipped"))
    assert merge_verification._configured_checks_executed(jobs)
    jobs[2]["conclusion"] = "skipped"
    assert not merge_verification._configured_checks_executed(jobs)
    assert not merge_verification._configured_checks_executed(jobs[-1:])
    assert merge_verification._configured_checks_executed([_job("lint", "failure", allowed=True), _job("test", "success")])


@pytest.mark.parametrize(
    ("on", "might_push"),
    [
        ("push", True),
        (["pull_request", "push"], True),
        ({"pull_request": ""}, False),
        ({"push": {"branches": ["main"]}}, False),
        ({"push": {"branches": ["main", "fix/demo"]}}, True),
        ({"push": {"branches": ["fix/**"]}}, True),
        ({"push": {"branches": []}}, True),
    ],
)
def test_only_unambiguous_github_config_proves_exclusion(on, might_push):
    assert merge_verification._might_push(on, "fix/demo") is might_push


def test_cmd_edit_checks_merge_metadata_before_persisting_it(tmp_path, monkeypatch, capsys):
    notes = _setup_notes(tmp_path)
    name = "20261123-175351-001.md"
    path = _write_awi_file(notes, name, target_repo=_REPO)
    original = path.read_bytes()
    proposal = tmp_path / "merge.md"
    proposal.write_text(_body().replace("merge_branch: fix/demo", "merge_branch: -bad"), encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    def unexpected(*_args):
        pytest.fail("形式が不正なブランチで照会した")

    monkeypatch.setattr(commit_ci, "run_list_fn", unexpected)
    with pytest.raises(SystemExit) as exit_info:
        atk.main(["wi", "edit", name, "--target-repo", _REPO, "--body-file", str(proposal)], home=tmp_path)
    assert exit_info.value.code != 0
    assert "対象リポジトリとブランチが必要" in capsys.readouterr().err
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("source", "allowed"), [("push", True), ("api", True), ("web", True), ("merge_request_event", False), (None, False)]
)
def test_gitlab_merge_gate_preserves_observed_pipeline_source(monkeypatch, source, allowed):
    repository = "gitlab.example.com/group/project"
    body = _body().replace(_REPO, repository)
    pipeline = {"id": 7, "status": "success", "sha": _COMMIT}
    if source is not None:
        pipeline["source"] = source

    def forge_json(command, *_args, **_kwargs):
        if command[:3] == ["glab", "ci", "list"]:
            return [pipeline]
        assert command[0:2] == ["glab", "api"]
        assert "pipelines/7/jobs?" in command[2]
        return [{"id": 8, "name": "test", "status": "success", "allow_failure": False}]

    monkeypatch.setattr(wait_ci_forge, "run_forge_json_command", forge_json)
    monkeypatch.setattr(wait_ci_forge, "gitlab_ci_exclusion", lambda *_args, **_kwargs: None)
    if allowed:
        kind = "プッシュ時" if source == "push" else "手動起動"
        assert merge_verification.check(body, head=_COMMIT).message.endswith(f"{kind}のCI成功: 7")
    else:
        with pytest.raises(ActionableError, match="CIが未確認"):
            merge_verification.check(body, head=_COMMIT)


def test_gitlab_merge_failure_reports_only_blocking_jobs(monkeypatch):
    def forge_json(command, *_args, **_kwargs):
        if command[:3] == ["glab", "ci", "list"]:
            return [{"id": 7, "status": "manual", "sha": _COMMIT, "source": "push"}]
        assert "pipelines/7/jobs?" in command[2]
        return [
            {"id": 8, "name": "deploy", "status": "manual", "allow_failure": False},
            {"id": 9, "name": "preview", "status": "manual", "allow_failure": True},
            {"id": 10, "name": "lint", "status": "failed", "allow_failure": True},
        ]

    monkeypatch.setattr(wait_ci_forge, "run_forge_json_command", forge_json)
    with pytest.raises(merge_verification.FailedCiError) as failure:
        merge_verification.check(_body().replace(_REPO, "gitlab.example.com/group/project"), head=_COMMIT)
    message = str(failure.value)
    assert "deploy" in message
    assert "preview" not in message
    assert "lint" not in message


def test_failed_ci_reports_failed_jobs_and_tests_without_the_full_log(monkeypatch):
    run = {
        "databaseId": 7,
        "headSha": _COMMIT,
        "status": "completed",
        "conclusion": "failure",
        "event": "push",
        "workflowName": "CI",
    }
    jobs = [
        {"name": "lint", "status": "completed", "conclusion": "success", "databaseId": 1},
        {"name": "pytest (3.15)", "status": "completed", "conclusion": "failure", "databaseId": 2},
    ]
    log = (
        "2026-11-30T00:00:00Z setup\n"
        "pytest\tRun\tFAILED agent_toolkit/a_test.py::test_slow - Timeout >30.0s\n"
        "pytest\tRun\tFAILED agent_toolkit/a_test.py::test_slow - Timeout >30.0s\n"
        '{"kind":"command","command":"mypy","status":"failed","rc":1}\n' + "cleanup noise\n" * 1000
    )
    requested = []

    def fake_run(command, **_kwargs):
        requested.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=log.encode(), stderr=b"")

    monkeypatch.setattr(commit_ci, "run_list_fn", lambda *_args: lambda _sha: [run])
    monkeypatch.setattr(wait_ci_forge, "gh_job_list", lambda *_args: jobs)
    monkeypatch.setattr(process_tree, "run_with_timeout", fake_run)

    with pytest.raises(ActionableError) as failure:
        merge_verification.check(_body(), head=_COMMIT)

    message = str(failure.value)
    assert "失敗したジョブ: pytest (3.15)" in message
    assert "lint" not in message
    assert "失敗した試験・コマンド: agent_toolkit/a_test.py::test_slow, mypy" in message
    assert message.count("test_slow") == 1
    assert len(message) < 400
    assert requested == [["gh", "run", "view", "--repo", "example/test", "--job", "2", "--log-failed"]]


@pytest.mark.parametrize(("status", "conclusion"), [("completed", "success"), ("completed", "failure"), ("in_progress", None)])
def test_github_dispatch_cannot_fall_back_to_publication_ci(monkeypatch, status, conclusion):
    run = {
        "databaseId": 4,
        "headSha": _COMMIT,
        "status": status,
        "conclusion": conclusion,
        "event": "workflow_dispatch",
        "workflowName": "CI",
    }
    monkeypatch.setattr(commit_ci, "run_list_fn", lambda *_args: lambda _sha: [run])
    monkeypatch.setattr(wait_ci_forge, "gh_job_list", lambda *_args: [{"name": "test", "conclusion": "success"}])

    def unexpected(*_args):
        pytest.fail("対象OIDでCIが実行されていたため、公開先のCIを照会しない")

    monkeypatch.setattr(merge_verification, "_github_workflows", unexpected)
    if conclusion == "success":
        assert "手動起動のCI成功: 4" in merge_verification.check(_body(), head=_COMMIT).message
    else:
        pending = status != "completed"
        with pytest.raises(ActionableError, match="CIが終わっていない" if pending else "CIが成功していない") as caught:
            merge_verification.check(_body(), head=_COMMIT)
        assert isinstance(caught.value, merge_verification.PendingCiError) is pending


@pytest.mark.parametrize(
    ("alternatives", "expected"),
    [
        ([("CI", {"push": {"branches": ["develop"]}})], True),
        ([("CI", {"pull_request": ""})], False),
        ([("CI", {"pull_request": ""}), ("Other", {"push": {"branches": ["develop"]}})], False),
    ],
)
def test_github_publication_needs_the_selected_workflow(monkeypatch, alternatives, expected):
    body = _body().replace("merge_branch: fix/demo", "merge_branch: fix/demo\ntarget_branch: develop")
    monkeypatch.setattr(commit_ci, "run_list_fn", lambda *_args: lambda _sha: [])
    monkeypatch.setattr(merge_verification, "_github_workflows", lambda _repo, sha: alternatives if sha == _COMMIT else None)
    if expected:
        assert "公開工程のCI成功" in (merge_verification.check(body, head=_COMMIT).info or "")
    else:
        with pytest.raises(ActionableError, match="同等の検証結果が無い"):
            merge_verification.check(body, head=_COMMIT)


_BRANCH_RULE = """test: {rules: [{if: '$CI_COMMIT_BRANCH == "develop"'}], script: [make test]}"""


@pytest.mark.parametrize(
    ("target_jobs", "merged", "candidate_yaml", "allowed"),
    [
        ([{"name": "test"}], _BRANCH_RULE, _BRANCH_RULE, True),
        ([{"name": "test"}], _BRANCH_RULE, "test: {script: [other]}", False),
        ([{"name": "test"}], "test: {rules: [{exists: [Makefile]}]}", "test: {rules: [{exists: [Makefile]}]}", False),
        ([{"name": "test"}], "test: {only: {changes: [src/**]}}", "test: {only: {changes: [src/**]}}", False),
        (
            [{"name": "test"}],
            'test: {only: {variables: ["$CI_COMMIT_TITLE"]}}',
            'test: {only: {variables: ["$CI_COMMIT_TITLE"]}}',
            False,
        ),
        (
            [{"name": "test"}],
            'test: {except: {variables: ["$CI_COMMIT_TITLE"]}}',
            'test: {except: {variables: ["$CI_COMMIT_TITLE"]}}',
            False,
        ),
        ([{"name": "test"}], 'test: {rules: [{if: "$CI_COMMIT_TITLE"}]}', 'test: {rules: [{if: "$CI_COMMIT_TITLE"}]}', False),
        ([], _BRANCH_RULE, _BRANCH_RULE, False),
        (None, None, None, False),
    ],
)
def test_gitlab_publication_queries_target_ref_at_candidate_oid(monkeypatch, target_jobs, merged, candidate_yaml, allowed):
    body = _body().replace(_REPO, "gitlab.example.com/group/project")
    body = body.replace("merge_branch: fix/demo", "merge_branch: fix/demo\ntarget_branch: develop")
    refs = []
    monkeypatch.setattr(commit_ci, "run_list_fn", lambda *_args: lambda _sha: [])

    def response(command, *_args, **_kwargs):
        query = parse_qs(urlsplit(command[2]).query)
        assert query["content_ref"] == [_COMMIT]
        assert query["include_jobs"] == ["true"]
        (ref,) = query["dry_run_ref"]
        (dry_run,) = query["dry_run"]
        refs.append((ref, dry_run))
        if ref == "fix/demo":
            return {
                "valid": False,
                "jobs": [],
                "errors": ["The pipeline did not run. Review the workflow:rules configuration for the pipeline."],
            }
        if target_jobs is None:
            raise wait_ci_forge.RunListError("fixture: CI Lint unavailable")
        return {"valid": True, "jobs": target_jobs, "merged_yaml": merged if dry_run == "true" else candidate_yaml}

    monkeypatch.setattr(wait_ci_forge, "run_forge_json_command", response)
    if allowed:
        assert "公開工程のCI成功" in (merge_verification.check(body, head=_COMMIT).info or "")
    else:
        with pytest.raises(ActionableError, match="同等の検証結果が無い"):
            merge_verification.check(body, head=_COMMIT)
    assert refs == [("fix/demo", "true"), ("develop", "true")] + ([("develop", "false")] if target_jobs else [])


@pytest.mark.parametrize(
    ("status", "sha", "error"),
    [
        ("success", _COMMIT, None),
        ("failed", _COMMIT, "CIが成功していない"),
        ("success", "b" * 40, "子パイプラインを確認できない"),
    ],
)
def test_gitlab_bridge_only_parent_uses_its_candidate_child_jobs(monkeypatch, status, sha, error):
    body = _body().replace(_REPO, "gitlab.example.com/group/project")

    def response(command, *_args, **_kwargs):
        if command[:3] == ["glab", "ci", "list"]:
            return [{"id": 7, "project_id": 3, "sha": _COMMIT, "source": "api", "status": "success"}]
        route = command[2].split("pipelines/")[1].split("?")[0]
        match route:
            case "7/bridges":
                return [{"downstream_pipeline": {"id": 8, "project_id": 3}}]
            case "8":
                return {"id": 8, "project_id": 3, "sha": sha, "source": "parent_pipeline", "status": status}
            case "8/bridges" | "7/jobs":
                return []
            case "8/jobs":
                return [{"id": 9, "name": "test", "status": status, "allow_failure": False}]
            case _:
                pytest.fail(f"予期しないGitLab照会: {command}")

    monkeypatch.setattr(wait_ci_forge, "run_forge_json_command", response)
    if error is None:
        assert "手動起動のCI成功: 7" in merge_verification.check(body, head=_COMMIT).message
    else:
        with pytest.raises(ActionableError, match=error):
            merge_verification.check(body, head=_COMMIT)
