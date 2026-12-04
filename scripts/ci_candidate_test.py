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
    assert ci_candidate.main([sha, "--verification-manages-slot"]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]
    assert "refs/heads/ci-candidate/" + sha[:12] in calls[0]
    assert _branches(origin) == ""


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
