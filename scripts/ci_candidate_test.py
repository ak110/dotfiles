import pathlib

import ci_candidate
import pytest
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git


def _candidate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, str]:
    origin = tmp_path / "origin.git"
    run_git(tmp_path, "init", "--bare", str(origin))
    repository = init_repository(tmp_path / "repo")
    (repository / "file").write_text("候補\n", encoding="utf-8")
    sha = commit_all(repository, "候補")
    run_git(repository, "remote", "add", "origin", str(origin))
    monkeypatch.chdir(repository)
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda _repository, _branch, _sha: None)
    return repository, origin, sha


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
    assert "refs/heads/ci-candidate/" + sha[:12] in calls[0]
    assert _branches(origin) == ""


@pytest.mark.parametrize("change", ["before", "after", "absent"])
def test_cleanup_preserves_a_replaced_candidate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    ref = f"refs/heads/ci-candidate/{sha[:12]}"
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
    assert _branches(origin) == f"refs/heads/ci-candidate/{sha[:12]} {sha}"


def test_timeout_keeps_the_run_and_rerun_resumes_waiting_without_pushing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert _branches(origin) == f"refs/heads/ci-candidate/{sha[:12]} {sha}"
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--baseline"]
    assert _branches(origin) == ""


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
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda _repository, _branch, _sha: "https://example.org/runs/1")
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
        [f"src/m{index}.py" for index in range(199)],
        ["scripts/ci_notes.md", "scripts/pyfltr_precommit.py", "docs/github.md"],
        ["agent-toolkit/agent_toolkit/_testing/scenarios.py", "share/settings.posix.json", "bin/atk"],
        ["pytools/media_remote/_window_api.py", "agent-toolkit/agent_toolkit/session_review_window_test.py"],
        [".chezmoi-source/dot_claude/rules/run_notes.md", ".chezmoi-source/dot_config/update.toml"],
    ],
)
def test_required_reasons_are_empty_outside_the_conditions(paths: list[str]) -> None:
    assert ci_candidate.required_reasons(paths) == []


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


def test_required_only_needs_the_integration_target(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _candidate(tmp_path, monkeypatch)
    assert ci_candidate.main(["--required-only"]) == ci_candidate.wait_ci.EXIT_USAGE
