import json
import pathlib
import re

import ci_candidate
import pytest
import verification_records
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git


def _candidate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, str]:
    origin = tmp_path / "origin.git"
    run_git(tmp_path, "init", "--bare", str(origin))
    repository = init_repository(tmp_path / "repo", commit_message="統合先")
    run_git(repository, "branch", "develop")
    (repository / "file").write_text("候補\n", encoding="utf-8")
    sha = commit_all(repository, "候補")
    run_git(repository, "remote", "add", "origin", str(origin))
    monkeypatch.chdir(repository)
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda _repository, _prefix, _sha: None)
    _fake_local_check(monkeypatch)
    return repository, origin, sha


def _fake_local_check(monkeypatch: pytest.MonkeyPatch, code: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def check(argv: list[str]) -> int:
        calls.append(argv)
        return code

    monkeypatch.setattr(ci_candidate.pyfltr_precommit, "main", check)
    return calls


def _own_branch() -> str:
    return ci_candidate._own_branch("ci-candidate/")


def _branches(origin: pathlib.Path) -> str:
    return run_git(origin, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads").stdout.strip()


def _fake_ci(monkeypatch: pytest.MonkeyPatch, origin: pathlib.Path, results: list[int]) -> list[list[str]]:
    calls: list[list[str]] = []

    def wait(argv: list[str]) -> int:
        calls.append(argv)
        if argv[0] == "--write-baseline":
            pathlib.Path(argv[1]).write_text("{}", encoding="utf-8")
            return 0
        assert _branches(origin), "CIの待機中は一時ブランチがoriginにある"
        return results.pop(0)

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    return calls


def test_success_pushes_candidate_waits_for_ci_and_removes_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]
    assert f"refs/heads/{_own_branch()}" in calls[0]
    assert _branches(origin) == ""


def test_candidate_that_fails_local_checks_is_not_pushed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    checks = _fake_local_check(monkeypatch, code=2)
    calls = _fake_ci(monkeypatch, origin, [])
    # 基点が統合先に含まれない記録は、検査を省く根拠にしない。  pyfltr: allow-comment
    verification_records.record_review_static_success(repository, sha, sha)
    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    assert checks == [["--review-static", git_output(repository, "rev-parse", "develop")]]
    assert calls == [] and _branches(origin) == ""


def test_candidate_with_a_local_success_record_is_pushed_without_checking_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    checks = _fake_local_check(monkeypatch, code=1)
    calls = _fake_ci(monkeypatch, origin, [0])
    verification_records.record_review_static_success(repository, sha, git_output(repository, "rev-parse", "develop"))
    assert ci_candidate.main([]) == 0
    assert checks == [] and [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_queue_candidate_is_pushed_without_the_local_check(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, origin, _ = _candidate(tmp_path, monkeypatch)
    checks = _fake_local_check(monkeypatch, code=1)
    calls = _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.verify(None, prefix="ci-candidate/", timeout=1.0, local_check=False) == 0
    assert checks == [] and [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_new_candidate_replaces_the_previous_one_of_the_same_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, first = _candidate(tmp_path, monkeypatch)
    seen: list[str] = []

    def wait(argv: list[str]) -> int:
        if argv[0] != "--write-baseline":
            seen.append(_branches(origin))
            return ci_candidate.wait_ci.EXIT_TIMEOUT if len(seen) == 1 else 0
        return 0

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    assert ci_candidate.main([first]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    # 修正で履歴を書き換えた候補も、前の候補の子孫でなくても置き換える。  pyfltr: allow-comment
    (repository / "file").write_text("修正\n", encoding="utf-8")
    run_git(repository, "commit", "--all", "--amend", "--message", "修正した候補")
    second = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    assert ci_candidate.main([]) == 0
    assert seen == [f"refs/heads/{_own_branch()} {sha}" for sha in (first, second)]
    assert _branches(origin) == ""


def test_waiter_of_a_replaced_candidate_is_told_to_rerun(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    (repository / "file").write_text("新しい候補\n", encoding="utf-8")
    newer = commit_all(repository, "新しい候補")
    run_git(repository, "checkout", "--quiet", sha)

    def wait(argv: list[str]) -> int:
        if argv[0] == "--write-baseline":
            return 0
        run_git(repository, "push", "--force", "origin", f"{newer}:refs/heads/{_own_branch()}")
        print("次の操作: `--follow-cancelled`を付けて再実行する")
        return ci_candidate.wait_ci.EXIT_CI_FAILED

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert _branches(origin) == f"refs/heads/{_own_branch()} {newer}"
    output = capsys.readouterr().out
    last = output.splitlines()[-1]
    assert newer in last and "置き換わった" in last and "次の操作: 同じ引数で再実行し" in last
    assert "成功しなかった" not in output


@pytest.mark.parametrize(
    "code", [0, ci_candidate.wait_ci.EXIT_CI_FAILED, ci_candidate.wait_ci.EXIT_TIMEOUT, ci_candidate.wait_ci.EXIT_GH_ERROR]
)
def test_same_commit_running_for_another_worktree_is_shared(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    branches = _branches(origin)
    worktree = tmp_path / "other"
    run_git(repository, "worktree", "add", "--detach", str(worktree), sha)
    first = _own_branch()
    monkeypatch.chdir(worktree)
    assert _own_branch() != first
    calls = _fake_ci(monkeypatch, origin, [code])
    assert ci_candidate.main([sha]) == code
    assert [call[0] for call in calls] == ["--baseline"]
    assert _branches(origin) == branches


def test_unregistered_run_of_another_worktree_is_replaced_by_an_own_run(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    branches = _branches(origin)
    worktree = tmp_path / "other"
    run_git(repository, "worktree", "add", "--detach", str(worktree), sha)
    monkeypatch.chdir(worktree)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_NO_RUNS, 0])
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--baseline", "--write-baseline", "--baseline"]
    assert f"refs/heads/{_own_branch()}" in calls[1]
    assert _branches(origin) == branches


def test_branch_name_does_not_expose_the_host_or_the_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _candidate(tmp_path, monkeypatch)
    assert re.fullmatch(r"ci-candidate/[0-9a-f]{12}", _own_branch())


@pytest.mark.parametrize(
    ("branch", "conclusion", "reused"),
    [("ci-candidate/other", "success", True), ("ci-candidate/other", "failure", False), ("fix/topic", "success", False)],
)
def test_only_successful_candidate_runs_are_reused(
    monkeypatch: pytest.MonkeyPatch, branch: str, conclusion: str, *, reused: bool
) -> None:
    url = "https://example.org/runs/1"
    runs = [{"status": "completed", "conclusion": conclusion, "url": url, "headBranch": branch}]
    monkeypatch.setattr(ci_candidate, "_run", lambda *_argv: json.dumps(runs))
    assert ci_candidate._succeeded("example/dotfiles", "ci-candidate/", "a" * 40) == (url if reused else None)


@pytest.mark.parametrize("change", ["before", "after", "absent"])
def test_cleanup_preserves_a_replaced_candidate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    ref = f"refs/heads/{_own_branch()}"
    _fake_ci(monkeypatch, origin, [0])
    read_head = ci_candidate._remote_head
    replacement: str | None = None

    def replace() -> None:
        nonlocal replacement
        if change == "absent":
            run_git(origin, "update-ref", "-d", ref, sha)
            replacement = ""
        else:
            (repository / "file").write_text("別の更新\n", encoding="utf-8")
            replacement = commit_all(repository, "別の更新")
            run_git(repository, "push", "origin", f"{replacement}:{ref}")

    def remote_head(branch: str) -> str:
        if _branches(origin) != f"{ref} {sha}":
            return read_head(branch)
        if change != "after":
            replace()
        observed = read_head(branch)
        if change == "after":
            replace()
        return observed

    monkeypatch.setattr(ci_candidate, "_remote_head", remote_head)
    assert ci_candidate.main([sha]) == 0
    assert replacement is not None
    assert _branches(origin) == (f"{ref} {replacement}" if replacement else "")


def test_failed_deletion_of_the_candidate_is_reported(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    run_git(origin, "config", "receive.denyDeletes", "true")
    _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.main([sha]) == 3
    assert _branches(origin) == f"refs/heads/{_own_branch()} {sha}"


def test_timeout_keeps_the_run_and_rerun_resumes_waiting_without_pushing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert _branches(origin) == f"refs/heads/{_own_branch()} {sha}"
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--baseline"]
    assert _branches(origin) == ""


def test_failed_query_keeps_the_run_and_rerun_resumes_waiting_without_pushing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_GH_ERROR, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_GH_ERROR
    assert _branches(origin) == f"refs/heads/{_own_branch()} {sha}"
    output = capsys.readouterr().out
    assert "照会できなかった" in output and "同じ引数で再実行すると、同じrunの待機を再開する" in output
    assert "失敗を直したcommit" not in output
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--baseline"]
    assert _branches(origin) == ""


def test_unregistered_run_is_started_again_by_the_same_command(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_NO_RUNS, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_NO_RUNS
    assert _branches(origin) == ""
    output = capsys.readouterr().out
    assert "登録されなかった" in output and "同じ引数で再実行し" in output
    assert "失敗を直したcommit" not in output
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--write-baseline", "--baseline"]


def test_failure_removes_branch_so_a_rerun_starts_a_new_run(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_CI_FAILED, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    assert _branches(origin) == ""
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--write-baseline", "--baseline"]


def test_early_failure_points_to_existing_run_only_for_candidate(tmp_path, monkeypatch, capsys):
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    records = ci_candidate.wait_ci_records

    def wait(argv):
        if argv[0] == "--write-baseline":
            pathlib.Path(argv[1]).write_text("{}", encoding="utf-8")
            return 0
        job = records.JobRecord(
            databaseId=11, runId=7, status="completed", conclusion="failure", name="test", allowFailure=False, url=""
        )
        return records._report_new_failures(
            [{"databaseId": 7, "status": "in_progress"}], [job], "github", "example/dotfiles", set(), lambda _: None
        )

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    assert ci_candidate.main([sha]) == records.EXIT_NEW_FAILURE
    assert _branches(origin) == ""
    error = capsys.readouterr().err
    assert f"gh run list --commit {sha}" in error and "gh run view" in error
    assert "同じ引数" not in error
    assert wait(["--baseline"]) == records.EXIT_NEW_FAILURE
    assert "同じ引数" in capsys.readouterr().err


def test_commit_that_already_passed_ci_is_not_run_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [])
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda _repository, _prefix, _sha: "https://example.org/runs/1")
    assert ci_candidate.main([sha]) == 0
    assert calls == []
    assert _branches(origin) == ""


def test_candidate_must_contain_the_integration_target(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, _sha = _candidate(tmp_path, monkeypatch)
    tree = run_git(repository, "write-tree").stdout.strip()
    unrelated = run_git(repository, "commit-tree", tree, "-m", "別系統").stdout.strip()
    calls = _fake_ci(monkeypatch, origin, [])
    assert ci_candidate.main([unrelated]) == ci_candidate.wait_ci.EXIT_USAGE
    assert calls == []


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ([f"src/m{index}.py" for index in range(200)], "200件以上"),
        (".github/workflows/ci.yaml", "CIの設定"),
        ("scripts/ci_owner.py", "CIの設定"),
        ("agent-toolkit/agent_toolkit/_testing/work_scenarios.py", "性能検査"),
        ("agent-toolkit/agent_toolkit/perf_regression_test.py", "性能検査"),
        ("bin/atk.cmd", "Windows"),
        ("share/setup.ps1", "Windows"),
        (".chezmoi-source/run_setup-windows.ps1.tmpl", "Windows"),
        ("share/claude_settings_json_managed.win32.json", "Windows"),
        (".github/actions/ci-test-windows/action.yml", "Windows"),
        ("agent-toolkit/agent_toolkit/_agents_server/windows_service_transport.py", "Windows"),
        ("agent-toolkit/agent_toolkit/_agents_server/windows_service_transport_test.py", "Windows"),
        ("libexec/update_stopped_windows_test.py", "Windows"),
        ("pytools/Windows_Setup.py", "Windows"),
        ("libexec/update_dotfiles.py", "更新経路"),
        ("libexec/_update_dotfiles_pty_runner.py", "更新経路"),
        ("bin/update-dotfiles", "更新経路"),
        ("scripts/check_update_dotfiles_upgrade.py", "更新経路"),
        (".chezmoi-source/run_after_post-apply.sh.tmpl", "更新経路"),
        (".chezmoi-source/.chezmoi.toml.tmpl", "更新経路"),
        (".chezmoiroot", "更新経路"),
    ],
)
def test_required_reasons_match_each_condition(paths: list[str] | str, expected: str) -> None:
    reasons = ci_candidate.required_reasons([paths] if isinstance(paths, str) else paths)
    assert any(expected in reason for reason in reasons), reasons


@pytest.mark.parametrize(
    "paths",
    [
        [f"src/m{index}.md" for index in range(199)],
        ["scripts/ci_notes.md", "docs/github.md"],
        ["share/settings.posix.json", "bin/atk"],
        [".chezmoi-source/dot_claude/rules/run_notes.md", ".chezmoi-source/dot_config/update.toml"],
    ],
)
def test_required_reasons_are_empty_outside_the_conditions(paths: list[str]) -> None:
    assert ci_candidate.required_reasons(paths) == []


@pytest.mark.parametrize(
    "paths",
    [
        ["scripts/pyfltr_precommit.py", "agent-toolkit/agent_toolkit/_testing/scenarios.py"],
        ["pytools/media_remote/_window_api.py", "agent-toolkit/agent_toolkit/session_review_window_test.py"],
        [f"src/m{index}.py" for index in range(200)],
    ],
)
def test_locally_checkable_python_needs_ci_only_for_integration(paths: list[str]) -> None:
    assert ci_candidate.ci_only_reasons(paths) == []
    assert any("Python" in reason for reason in ci_candidate.required_reasons(paths))


def test_required_only_skips_push_when_no_condition_matches(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, base = _candidate(tmp_path, monkeypatch)
    (repository / "file").write_text("変更\n", encoding="utf-8")
    commit_all(repository, "小さな変更")
    calls = _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.main([base, "--required-only"]) == 0
    assert calls == [] and _branches(origin) == ""


def test_required_only_waits_for_ci_when_a_condition_matches(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, base = _candidate(tmp_path, monkeypatch)
    (repository / "setup.ps1").write_text("Write-Output 1\n", encoding="utf-8")
    commit_all(repository, "Windowsの経路")
    calls = _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.main([base, "--required-only"]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_candidate_must_contain_the_released_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    (repository / "file").write_text("公開した修正\n", encoding="utf-8")
    released = commit_all(repository, "公開した修正")
    run_git(repository, "push", "origin", f"{released}:refs/heads/master")
    run_git(repository, "checkout", "--quiet", sha)
    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert not calls and _branches(origin) == f"refs/heads/master {released}"
    assert released in (output := capsys.readouterr().out) and "git merge origin/master" in output
    run_git(repository, "merge", "--quiet", released)
    assert ci_candidate.main([]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_required_only_needs_the_integration_target(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _candidate(tmp_path, monkeypatch)
    assert ci_candidate.main(["--required-only"]) == ci_candidate.wait_ci.EXIT_USAGE
